"""初回観測の対象日を固定し、既存の評価・要約・配信を段階的に実行する。"""

import argparse
import json
import os
import shutil
import subprocess
import time as clock
import uuid
from collections import Counter
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

import daily_notice
import daily_digest
import deliver_digest
import evaluate_research
import independent_review
import selected_summaries
import summarize
from digest_history import read, write
from discord_sender import send_message
from gemini_summary import CONFIG as GEMINI
from history_branch import git, update
from research_screen import PROFILE, screen
from secondary_review import CONFIG as REVIEW
from summary_inputs import fingerprint
from summary_budget import RESERVATION_MARGIN, day as quota_day, events
from summary_transient import TRANSIENT as TRANSIENT_ERRORS

JST = ZoneInfo("Asia/Tokyo")
DAY = timedelta(days=1)
RETRY_DAYS = 7
HEADROOM = 20
DEFERRED = {"time_deferred", "pacific_deferred"}


class HistoryError(RuntimeError):
    """履歴の読み取り・予約・確定に失敗して処理を中断した。"""


def exit_code(report):
    if report.get("phase") == "plan":
        return int(report["outcome"] == "interrupted")
    failures = {"delivery_stopped", "review_stopped", "summary_stopped", "budget_limited",
                "transient_stopped", "summary_deadline", "stage_error", "missed_deadline",
                "delivery_unknown", "notice_unknown", "notice_failed", "reservation_pending",
                "delivery_failed", "api_timeout", "reservation_unverified", "api_unknown", "reservation_expired"}
    return int(bool(failures.intersection(report.get("signals", []))))


def window(day):
    end = datetime.combine(day, time(9), JST)
    return end - DAY, end


def stamp(value):
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("観測日時にタイムゾーンがありません")
    return parsed


def cohort(root, dest, day):
    """日別母集団を一次選別の前に固定し、抜き取りや候補上限も日内で適用する。"""
    start, end = window(day)
    shutil.copyfile(root / "cursor.json", dest / "cursor.json")
    count = 0
    for path in (root / "papers").glob("*/*.json"):
        if start <= stamp(read(path)["first_seen_at"]) < end:
            target = dest / path.relative_to(root)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
            count += 1
    return count


def coverage(root, day, now):
    start, end = window(day)
    until = min(now, end)
    times, gaps = [], set()
    metadata = Counter()
    for month in {start.astimezone(UTC).strftime("%Y-%m"), end.astimezone(UTC).strftime("%Y-%m")}:
        for path in (root / "runs" / month).glob("*.json"):
            event = read(path)
            t = stamp(event["retrieved_at"])
            gap = event.get("suspected_gap")
            if gap and stamp(gap["end"]) > start and (not gap["start"] or stamp(gap["start"]) < until):
                gaps.update(gap["reasons"])
            if start <= t < until:
                if event.get("metadata_retry", {}).get("failed") or event.get("recent_listing", {}).get("failed"):
                    metadata["incomplete_runs"] += 1
                for key in ("attempted", "succeeded", "failure_count"):
                    if key in event.get("metadata_retry", {}):
                        metadata[key] += event["metadata_retry"][key]
                if event["rss_status"] in ("success", "empty"):
                    times.append(t)
                else:
                    gaps.add("rss_" + event["rss_status"])
    edges = [start, *sorted(times), until]
    if not times or any(b - a > timedelta(minutes=55) for a, b in zip(edges, edges[1:])):
        gaps.add("observation_gap")
    return dict(metadata=dict(metadata), successful_observations=len(times), warnings=sorted(gaps), closed=now >= end)


def ledger_path(root, day):
    return root / "daily-pipeline" / f"{day}.json"


def state(root, day):
    p = ledger_path(root, day)
    return read(p) if p.exists() else dict(day=str(day), selections=[], attempts=[])


FUTURE_WORK = {"delivery", "summary", "retry", "review", "cooldown", "budget", "missing_input",
               "api_blocked"}


def recovery_work(root, day, groups, review, cfg, now):
    """未処理件数と自動処理可否を分離。実行時の予約・再照合は省略しない。"""
    work = Counter()
    model = summarize.SMOKE_MODEL
    try:
        summarize.require_running(root)
        history = summarize.checked_history(root, now)
    except summarize.Blocked:
        history = None

    def add_api(kind, tokens=0):
        if history is None:
            work["api_blocked"] += 1
            return
        reserve = HEADROOM if kind in ("review", "retry") else 0
        if evaluate_research.quota_wait(history, cfg, model, now, tokens, reserve) is None:
            work["budget"] += 1
            return
        work[kind] += 1

    for row in review["papers"]:
        status = row["status"]
        if status == "evaluated":
            continue
        if row.get("reason") == "size_limit":
            work["size_limit"] += 1
        elif status == "unevaluated":
            add_api("review")
        elif status == "system_error" and row.get("retry_state") == "retry":
            add_api("retry")
        elif status == "system_error":
            work[row["retry_state"]] += 1
        else:
            work[{"failed": "validation_failed", "insufficient": "missing_input"}.get(status, status)] += 1

    owners = {base: (path.stem, record) for path in (root / "deliveries").glob("*.json")
              for base, record in read(path)["papers"].items()}
    for group in groups:
        rows = selected_summaries.inspect(root, group, cfg, now)["papers"]
        for target, row in zip(group["selected"], rows, strict=True):
            owner, saved = owners.get(target["arxiv_id"], (None, None))
            status = row["status"]
            if saved:
                if owner != str(day) or saved["selection_id"] != group["selection_id"]:
                    continue
                parts = {part["status"] for part in saved["parts"]}
                if "unknown" in parts:
                    work["unknown"] += 1
                    continue
                if parts == {"sent"}:
                    continue
            if status == "reused":
                work["delivery"] += 1
            elif status == "pending" and not saved:
                add_api("summary", row["reserved_input_estimate"])
            else:
                work[{"transient_cooldown": "cooldown", "transient_daily_limit": "budget",
                      "missing_abstract": "missing_input"}.get(status, status)] += 1
    return dict(work)


def recovery_priority(root, day, saved, now, diagnostics):
    attempts = saved["attempts"]
    last = stamp(attempts[-1]["started"]).timestamp() if attempts else 0
    work = {}
    if saved.get("published") or saved.get("prepared") or saved["selections"]:
        cfg = json.loads(GEMINI.read_text())
        with TemporaryDirectory() as tmp:
            data = Path(tmp)
            cohort(root, data, day)
            review, _ = evaluate_research.run(
                "plan", data, "recovery", json.loads(PROFILE.read_text()), review_settings(),
                cfg, root, None, maximum=40, daily_retry_at=now)
            # 評価確定後、選出保存前に中断した場合も最新の選出を復元する。
            groups, _, holds = manifests(root, day, data, "recovery", cfg, "plan")
        work = recovery_work(root, day, groups, review, cfg, now)
        if holds:
            work["selection_held"] = len(holds)
    diagnostics[str(day)] = work
    # 初回配信（正常0件を含む）と明確に拒否された状態通知も実行可能。
    notice = not saved.get("published") or (attempts and attempts[-1].get("notice") == "failed")
    kinds = ("delivery", "summary", "retry", "review")
    if not notice and not any(work.get(k) for k in kinds):
        return None
    remaining = window(day)[1] + RETRY_DAYS * DAY - now
    return (remaining > DAY, *(not work.get(k) for k in kinds), last, day)


def choose_day(root, phase, first, now, diagnostics=None):
    """当日の準備・配信を優先し、期限内の滞留は復旧枠で1日ずつ扱う。"""
    today = now.astimezone(JST).date()
    if phase != "recover":
        if today < first or state(root, today).get("published"):
            return None
        return today if phase == "prepare" or now >= window(today)[1] else None

    if diagnostics is None:
        diagnostics = {}
    latest = today if now >= window(today)[1] else today - DAY
    candidates = []
    for offset in range(RETRY_DAYS):
        d = latest - offset * DAY
        if d < first or now >= window(d)[1] + RETRY_DAYS * DAY:
            continue
        s = state(root, d)
        interrupted = s["attempts"] and s["attempts"][-1].get("status") == "started"
        if not s.get("published") or s.get("retryable") or interrupted:
            priority = recovery_priority(root, d, s, now, diagnostics)
            if priority is not None:
                candidates.append(priority)
    return min(candidates)[-1] if candidates else None


def bind_dispatch(root, run_id, phase, first, now, diagnostics=None):
    """同一Actions runの再実行は、最初に確定した日（対象なしを含む）を使う。"""
    if not run_id.isascii() or not run_id.isdecimal():
        raise ValueError("Actions run IDが不正です")
    path = root / "daily-pipeline/dispatch" / (run_id + ".json")
    if path.exists():
        saved = read(path)
        if saved["phase"] != phase:
            raise ValueError("保存済みの実行フェーズが一致しません")
        if diagnostics is not None:
            diagnostics.update(saved.get("recovery_scan", {}))
        bound = date.fromisoformat(saved["day"]) if saved["day"] else None
        return bound if bound and bound >= first else None
    day = choose_day(root, phase, first, now, diagnostics)
    record = dict(phase=phase, day=str(day) if day else None)
    if diagnostics:
        record["recovery_scan"] = diagnostics
    write(path, record)
    return day


def review_settings():
    cfg = json.loads(REVIEW.read_text())
    return cfg | dict(method_version=independent_review.METHOD,
                      legacy_output_budget=cfg["output_tokens_per_paper"],
                      output_tokens_per_paper=cfg["independent_output_tokens_per_paper"],
                      summary_rpd_headroom=HEADROOM, max_seconds=300, max_requests=20)


def delivery_status(root, day):
    path = deliver_digest.path(root, str(day))
    papers = read(path)["papers"] if path.exists() else {}
    status = Counter()
    for paper in papers.values():
        parts = {part["status"] for part in paper["parts"]}
        if parts == {"sent"}:
            status["sent"] += 1
        elif "unknown" in parts:
            status["unknown"] += 1
        elif "failed" in parts:
            status["failed"] += 1
        else:
            status["planned"] += 1
    return dict(status)


def saved_groups(root, day, extra=()):
    s = state(root, day)
    keys = dict.fromkeys([*s["selections"], *s.get("prepared", []), *extra])
    groups = [daily_digest.load_selection(root, str(day), key) for key in keys]
    held = s.get("selection_holds", {})
    for key in dict.fromkeys(item["selection_id"] for item in held.values()):
        if key not in keys:
            group = daily_digest.load_selection(root, str(day), key)
            groups.append(dict(group, selected=[p for p in group["selected"]
                               if held.get(p["key"], {}).get("selection_id") == key]))
    return groups


def pending_targets(root, groups, cfg, attempted):
    # 分割済みの送信計画は内容を固定し、他日の所有分も生成しない。
    owned = {base for path in (root / "deliveries").glob("*.json") for base in read(path)["papers"]}
    pending = []
    seen = set(attempted)
    for group in groups:
        targets = []
        summary = selected_summaries.inspect(root, group, cfg)
        for target, row in zip(group["selected"], summary["papers"], strict=True):
            base = target["arxiv_id"]
            if row["status"] == "pending" and base not in owned and base not in seen and len(seen) < 10:
                daily_digest.selected_review(root, target)
                targets.append(target)
                seen.add(base)
        if targets:
            pending.append(dict(group, selected=targets))
    return pending


def persist_selection(root, group):
    day, key = group["digest_date"], group["selection_id"]
    if (root / "summary-selections" / day / (key + ".json")).exists():
        daily_digest.load_selection(root, day, key)
    else:
        selected_summaries.persist(root, group)


def manifests(root, day, data, commit, cfg, phase):
    """送信計画を固定し、現行の選出、未確定の旧選出の順に空き枠を割り当てる。"""
    s = state(root, day)
    path = deliver_digest.path(root, str(day))
    records = read(path)["papers"] if path.exists() else {}
    other = {base for file in (root / "deliveries").glob("*.json") if file != path
             for base in read(file)["papers"]}
    previous = saved_groups(root, day, (r["selection_id"] for r in records.values()))
    groups, candidates = [], []
    taken = set()
    for source in previous:
        fixed, free = [], []
        for paper in source["selected"]:
            base = paper["arxiv_id"]
            if base in records:
                if records[base]["selection_id"] == source["selection_id"]:
                    fixed.append(paper)
                    taken.add(paper["key"])
            elif base not in other:
                free.append(paper)
        if fixed:
            groups.append(dict(source, selected=fixed))
        if free:
            candidates.append(dict(source, selected=free))
    if len(taken) != len(records) or len(taken) > 10:
        raise HistoryError("送信計画と選出が一致しません")

    new, fallback, holds = selected_summaries.selection(
        data, root, commit, git(root, "rev-parse", "HEAD"), str(day), cfg,
        previous=candidates)
    overflow = [p["key"] for p in new["carryover"]]
    prepared = []
    for source in [new, *fallback]:
        eligible = [p for p in source["selected"] if p["key"] not in taken and p["arxiv_id"] not in other]
        slots = 10 - len(taken)
        for paper in eligible[slots:]:
            overflow.append(paper["key"])
            if source is not new:
                holds[paper["key"]] = dict(reason="daily_limit", selection_id=source["selection_id"])
        if not eligible[:slots]:
            continue
        wave = {k: v for k, v in source.items() if k not in ("schema_version", "selection_id")}
        wave["selected"] = [dict(p, position=i) for i, p in enumerate(eligible[:slots], 1)]
        wave["selection_id"] = fingerprint(wave)
        groups.append(wave)
        taken.update(p["key"] for p in wave["selected"])
        prepared.append(wave["selection_id"])
        if phase != "plan":
            persist_selection(root, wave)
    if phase != "plan":
        s["selection_holds"] = holds
        if phase == "prepare":
            s["prepared"] = prepared
        else:
            s["selections"] = [g["selection_id"] for g in groups]
            s["prepared"] = []
        write(ledger_path(root, day), s)
    return groups, sorted(set(overflow) - taken), holds


def pipeline(day, phase, snapshot, transaction, now, *, evaluate=evaluate_research.run,
             summarize_fn=summarize.execute, send=send_message):
    """snapshotは読み取り、transactionは条件付きpush完了までを担当する。"""
    start, end = window(day)
    if phase in ("publish", "recover") and now < end:
        raise ValueError("対象期間終了前には配信できません")
    if phase == "publish" and now >= end + RETRY_DAYS * DAY:
        expired = dict(day=str(day), phase=phase, started=now.isoformat(), outcome="expired",
                       signals=["missed_deadline"], retryable=False)
        def mark_expired(root):
            s = state(root, day)
            if not s.get("published"):
                s["attempts"].append(expired)
                write(ledger_path(root, day), dict(s, published=True, retryable=False))
        transaction(mark_expired)
        return expired
    if phase != "plan" and not start <= now < end + RETRY_DAYS * DAY:
        raise ValueError("自動処理の対象期間外です。過去日の確認にはplanを使用してください")
    cfg = json.loads(GEMINI.read_text())
    profile = json.loads(PROFILE.read_text())
    settings = review_settings()
    live = phase != "plan"
    generate = phase in ("prepare", "recover")
    run_id = uuid.uuid4().hex
    report = dict(day=str(day), phase=phase, started=now.isoformat(), run_id=run_id,
                  window=[start.isoformat(), end.isoformat()], signals=[], summary_stops=[], summary_requests=0)

    def record(root, final=False):
        s = state(root, day)
        attempt = dict(report, status="finished" if final else "started")
        s["attempts"] = [a for a in s["attempts"] if a["run_id"] != run_id] + [attempt]
        if final and phase in ("publish", "recover"):
            s.update(published=True, retryable=report["retryable"])
        write(ledger_path(root, day), s)

    attempted = set()
    summary_seconds = 300

    def summarize_pending(group):
        nonlocal summary_seconds
        targets = group["selected"]
        if summary_seconds < RESERVATION_MARGIN:
            report["summary_stops"].append("time_deferred")
            report["signals"].append("time_deferred")
            return False
        started = clock.monotonic()
        stats = {}
        try:
            summarize_fn("persist", cfg, Path.cwd(),
                         transaction=lambda code, dry, fn: (snapshot if dry else transaction)(fn),
                         selection=group, max_papers=len(targets),
                         max_seconds=int(summary_seconds), result_report=stats)
        except summarize.Blocked as exc:
            if stats.get("unconfirmed"):
                raise HistoryError from exc
            stats.update(stop="summary_blocked")
            stats.setdefault("reservations", 0)
        summary_seconds -= clock.monotonic() - started
        attempted.update(t["arxiv_id"] for t in targets)
        reason = stats["stop"]
        report["summary_stops"].append(reason)
        report["summary_requests"] += stats["reservations"]
        if reason in ("no_candidates", "max_papers"):
            return True
        if reason in DEFERRED:
            report["signals"].append(reason)
        elif reason in ("quota_limit", "short_limit_deadline"):
            report["signals"].append("budget_limited")
        else:
            report["signals"].append("summary_stopped")
            if stats.get("expiration_cause"):
                report["expiration_cause"] = stats["expiration_cause"]
                report["signals"].append("reservation_expired")
            if reason == "api_timeout":
                report["signals"].append("api_timeout")
            if reason in TRANSIENT_ERRORS:
                report["signals"].extend(["transient_stopped", "transient_hold"])
        return False

    if live:
        transaction(record)
    with TemporaryDirectory() as tmp:
        data = Path(tmp)

        def capture(root):
            return (git(root, "rev-parse", "HEAD"), cohort(root, data, day), coverage(root, day, now))

        commit, report["observed"], obs = snapshot(capture)
        report.update(data_commit=commit, observation=obs)
        if obs["warnings"]:
            report["signals"].append("observation_gap")
        if obs["metadata"].get("incomplete_runs"):
            report["signals"].append("observation_incomplete")
        if generate:
            def prior_targets(root):
                groups, _, _ = manifests(root, day, data, commit, cfg, "plan")
                pending = pending_targets(root, groups, cfg, attempted)
                # 予約の参照先には対象を絞る前の署名済み選出を保存する。
                needed = {g["selection_id"] for g in pending}
                for group in groups:
                    if group["selection_id"] in needed:
                        persist_selection(root, group)
                return pending

            prior = transaction(prior_targets)
            generate = all(summarize_pending(group) for group in prior)
        primary = screen(data, profile, commit)
        report.update(screened=primary["evaluated"], primary_passed=primary["selected"])
        review, _ = snapshot(lambda root: evaluate(
            "evaluate" if generate else "plan", data, commit, profile, settings, cfg, root,
            transaction, maximum=40, daily_retry_at=now))
        report.update(reused_evaluations=review["reused_evaluations"],
                      primary_changed=review["primary_changed"],
                      review_outstanding={r["key"]: dict(status=r["status"], reason=r.get("reason"))
                                          for r in review["papers"] if r["status"] != "evaluated"},
                      review_status=dict(review["status"]), evaluation_requests=review["usage"]["requests"],
                      review_stop=review["stop"], planned_evaluation_requests=review["planned_requests"])
        pending_review = sum(n for k, n in review["status"].items() if k != "evaluated")
        if pending_review:
            report["signals"].append("evaluation_incomplete")
        stop = review["stop"]
        if stop.startswith("履歴の予約・保存"):
            raise HistoryError("評価履歴の整合性を確認してください")
        headroom = stop == "日次または単発利用上限"
        if stop in DEFERRED:
            report["signals"].append(stop)
        elif headroom or stop == "短期上限の解除が期限外":
            report["signals"].append("budget_limited")
        elif stop not in ("completed", "completed_with_failures", "plan"):
            report["signals"].append("review_stopped")
        if review["usage"].get("expiration_cause"):
            report["expiration_cause"] = review["usage"]["expiration_cause"]
            report["signals"].append("reservation_expired")
        if stop == "api_timeout":
            report["signals"].append("api_timeout")
        if stop in TRANSIENT_ERRORS:
            report["signals"].append("transient_stopped")
        if any(r["reason"] in TRANSIENT_ERRORS for r in report["review_outstanding"].values()):
            report["signals"].append("transient_hold")
        if review["status"].get("reserved"):
            report["signals"].append("reservation_pending")

        def select_groups(root):
            return manifests(root, day, data, commit, cfg, phase)

        groups, overflow, report["selection_holds"] = (transaction if live else snapshot)(select_groups)

    if report["selection_holds"]:
        report["signals"].append("selection_held")

    if generate and (headroom or stop in DEFERRED or stop in ("completed", "completed_with_failures")):
        for group in snapshot(lambda root: pending_targets(root, groups, cfg, attempted)):
            if not summarize_pending(group):
                break

    counts = Counter(dict(selected=0, summary_complete=0, summary_failed=0))
    if snapshot(lambda root: delivery_status(root, day)).get("unknown"):
        report["signals"].append("delivery_unknown")
    for group in groups:
        key = group["selection_id"]

        def digest(root):
            return daily_digest.build(root, str(day), key, keys={p["key"] for p in group["selected"]})

        if phase in ("publish", "recover") and "delivery_stopped" not in report["signals"]:
            if not deliver_digest.deliver(transaction, digest, send, lambda _: None, skip_known_unknown=True):
                report["signals"].append("delivery_stopped")
        summary = snapshot(lambda root: selected_summaries.inspect(root, group, cfg))
        counts["summary_complete"] += summary["reused"]
        counts["selected"] += len(group["selected"])
        for p in summary["papers"]:
            if p["last_status"] == "failed":
                counts["summary_failed"] += 1
            if p["status"] == "reserved":
                report["signals"].append("reservation_pending")
            if p["failure"] == "reservation_expired":
                report["signals"].append("expiration_hold")
            elif p["status"].startswith("transient_") or p["failure"] in TRANSIENT_ERRORS:
                report["signals"].append("transient_hold")
    if counts["summary_complete"] < counts["selected"]:
        report["signals"].append("summary_incomplete")
    delivery = snapshot(lambda root: delivery_status(root, day))
    if delivery.get("unknown"):
        report["signals"].append("delivery_unknown")
    if delivery.get("failed"):
        report["signals"].append("delivery_failed")
    counts.update(already_sent=delivery.get("sent", 0), failed=delivery.get("failed", 0))
    def remaining(root):
        path = deliver_digest.path(root, str(day))
        records = read(path)["papers"] if path.exists() else {}
        return [p["key"] for g in groups for p in g["selected"]
                if p["arxiv_id"] not in records or
                any(part["status"] != "sent" for part in records[p["arxiv_id"]]["parts"])]
    outstanding = snapshot(remaining)
    report.update(delivery=delivery,
                  counts=dict(counts), selections=[g["selection_id"] for g in groups],
                  route_carryover=overflow, outstanding=outstanding)
    report["recovery_work"] = snapshot(lambda root: recovery_work(root, day, groups, review, cfg, now))
    if any(r["reason"] == "reservation_expired" for r in report["review_outstanding"].values()):
        report["signals"].append("expiration_hold")
    for signal in ("reservation_unverified", "api_unknown"):
        if report["recovery_work"].get(signal):
            report["signals"].append(signal)
    report["signals"] = sorted(set(report["signals"]))
    report["outcome"] = ("partial" if report["signals"] or not obs["closed"]
                         else "with_candidates" if counts["selected"] else "empty")
    report["retryable"] = (bool(FUTURE_WORK.intersection(report["recovery_work"]))
                           or any(h["reason"] == "missing_input" for h in report["selection_holds"].values()))
    report["delivery_pending"] = len(outstanding)
    report["failures"] = (review["status"].get("failed", 0) + review["status"].get("system_error", 0)
                          + counts["failed"] + counts["summary_failed"])
    def budget(root):
        current = quota_day(now)
        used = len(events(root, current))
        limit = cfg["project_limits"]["rpd"]
        return dict(pacific_day=str(current), reservations=used, remaining=max(0, limit - used),
                    available_for_review=max(0, limit - HEADROOM - used), summary_headroom=HEADROOM)
    report["shared_budget"] = snapshot(budget)
    if phase in ("plan", "publish", "recover"):
        previous = snapshot(lambda root: next((a for a in reversed(state(root, day)["attempts"])
                            if a["phase"] == "prepare"), None))
        report["notice_preview"] = daily_notice.message(report, previous)
    if phase in ("publish", "recover"):
        report["notice"] = daily_notice.notify(transaction, day, report["notice_preview"], send)
        if report["notice"] != "sent":
            report["outcome"] = "partial"
            report["signals"].append("notice_" + report["notice"])
            report["retryable"] |= report["notice"] == "failed"
    report["exit_code"] = exit_code(report)
    if live:
        transaction(lambda root: record(root, final=True))
    return report


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("phase", choices=("plan", "prepare", "publish", "recover"))
    p.add_argument("--date", type=date.fromisoformat)
    p.add_argument("--first-day", type=date.fromisoformat)
    p.add_argument("--history", type=Path)
    args = p.parse_args()
    if args.history and args.phase != "plan":
        p.error("--history は読み取り専用のplanに使用します")
    now = datetime.now(UTC)
    if os.getenv("GITHUB_EVENT_NAME") == "schedule":
        if os.getenv("DAILY_PIPELINE_ENABLED") != "true":
            return 0
        if args.date or not args.first_day:
            p.error("定期実行には運用開始日が必要です")
        if now.astimezone(JST).date() < args.first_day:
            print("運用開始日前のため処理をスキップしました")
            return 0
    code = Path.cwd()

    def snapshot(fn):
        return fn(args.history) if args.history else update(code, True, fn)

    def transaction(fn):
        return update(code, False, fn)

    if not args.date and not args.first_day:
        p.error("対象日または運用開始日を指定してください")
    day = args.date
    diagnostics = {}
    try:
        if day is None:
            if args.phase == "plan":
                day = snapshot(lambda root: choose_day(root, args.phase, args.first_day, now))
            else:
                day = transaction(lambda root: bind_dispatch(
                    root, os.environ["GITHUB_RUN_ID"], args.phase, args.first_day, now, diagnostics))
        result = pipeline(day, args.phase, snapshot, transaction, now) if day else {"outcome": "not_due"}
    except Exception as exc:
        # 外部例外の本文・認証情報はArtifactへ入れない。中断したattemptは履歴に残る。
        result = dict(day=str(day), phase=args.phase, outcome="interrupted", signals=["stage_error"])

        if isinstance(exc, (HistoryError, OSError, subprocess.CalledProcessError)):
            result["signals"].append("history_error")
        if day and args.phase in ("publish", "recover"):
            try:
                result["notice"] = daily_notice.notify(transaction, day, daily_notice.message(result), send_message)
            except Exception:
                result["notice"] = "storage_unavailable"

    if diagnostics:
        result["recovery_scan"] = diagnostics
        if result["outcome"] == "not_due":
            blocked = {kind for work in diagnostics.values() for kind in work}
            signals = {"budget": "budget_limited", "api_blocked": "review_stopped",
                       "reservation_unverified": "reservation_unverified", "api_unknown": "api_unknown",
                       "reserved": "reservation_pending", "unknown": "delivery_unknown"}
            result["signals"] = sorted(signals[k] for k in blocked & signals.keys())
            if result["signals"]:
                result["outcome"] = "partial"
    result["exit_code"] = exit_code(result)
    text = json.dumps(result, ensure_ascii=False, indent=2)
    Path("daily-pipeline.json").write_text(text + "\n")
    print(text)
    if summary_path := os.getenv("GITHUB_STEP_SUMMARY"):
        with Path(summary_path).open("a") as summary:
            summary.write(f"## 日次処理 {result.get('day', '')}　{result['outcome']}\n\n")
            for key in ("exit_code", "signals", "observed", "review_status", "counts", "delivery",
                        "evaluation_requests", "summary_requests", "review_stop", "summary_stops", "expiration_cause",
                        "reused_evaluations", "primary_changed", "selection_holds", "retryable", "recovery_work", "recovery_scan",
                        "delivery_pending", "shared_budget"):
                if key in result:
                    summary.write(f"- {key}　{json.dumps(result[key], ensure_ascii=False)}\n")
    return result["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
