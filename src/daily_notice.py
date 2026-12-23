"""日別状態の通知。本文が同一の通知と結果不明の通知は再送しない。"""

from digest_history import read, write
from discord_sender import WebhookRejected
from summary_inputs import fingerprint

LABELS = {
    "observation_gap": "観測に欠測・遅延あり",
    "observation_incomplete": "観測後のメタデータ補完・一覧照合が未完了",
    "evaluation_incomplete": "二次評価が未完了",
    "selection_held": "旧選出の一部を保留（入力・契約・日別枠を確認）",
    "summary_incomplete": "要約が未完了",
    "time_deferred": "実行残り時間不足のため予約前に繰越",
    "pacific_deferred": "太平洋時間の日付境界のため予約前に繰越",
    "reservation_expired": "API送信前に予約期限切れ、今回の生成を停止",
    "expiration_hold": "期限切れ予約の未完了案件あり",
    "reservation_unverified": "期限切れ予約の未送信を確認できず保留（履歴要照合）",
    "api_timeout": "API呼び出し開始後にタイムアウト",
    "api_unknown": "API送信結果不明（要照合）",
    "budget_limited": "API予算不足",
    "transient_hold": "未解消の一時障害あり",
    "transient_stopped": "今回の一時障害でAPI呼び出しを停止",
    "reservation_pending": "未確定のAPI予約あり（要照合）",
    "history_error": "履歴の読み取り・予約・保存に失敗",
    "delivery_failed": "Discordへの配信失敗あり",
    "review_stopped": "二次評価の安全停止",
    "summary_stopped": "要約の安全停止",
    "summary_deadline": "要約の実行期限到達",
    "delivery_unknown": "Discord送信結果不明（該当論文は要照合）",
    "delivery_stopped": "Discord送信途中で停止",
    "stage_error": "日次処理が異常終了",
}


def message(report, previous=None):
    signals = set(report["signals"])
    if "delivery_unknown" in signals and not report.get("delivery", {}).get("failed"):
        signals.discard("delivery_stopped")
    lines = [f"数学ダイジェスト運用状況　{report['day']}（JST）"]
    if "counts" in report:
        c = report["counts"]
        lines.append(f"選出 {c['selected']} 件・要約完了 {c['summary_complete']} 件・配信済み {c['already_sent']} 件")
    if report["outcome"] == "empty":
        lines.append("正常終了。配信対象は0件です。")
    elif signals:
        lines.extend(LABELS[s] for s in sorted(signals) if s in LABELS)
    else:
        lines.append("日次配信完了")
    if previous and signals & {"evaluation_incomplete", "summary_incomplete"}:
        if previous.get("status") == "started":
            lines.append("直近の準備処理は完了を確認できません。")
        causes = set(previous["signals"]) & {"time_deferred", "pacific_deferred", "reservation_expired",
                                             "api_timeout", "budget_limited", "transient_hold", "summary_stopped", "review_stopped"}
        if causes:
            lines.append("直近の準備時　" + "、".join(LABELS[s] for s in sorted(causes)))
    return "\n".join(lines)


def notify(transaction, day, content, send):
    key = fingerprint(content)

    def reserve(root):
        path = root / "daily-notices" / f"{day}.json"
        history = read(path) if path.exists() else {"messages": {}}
        saved = history["messages"].get(key, {})
        if saved.get("status") in ("sent", "unknown"):
            return saved["status"]
        history["messages"][key] = dict(content=content, status="unknown", attempts=saved.get("attempts", 0)+1)
        write(path, history)
        return "reserved"

    status = transaction(reserve)
    if status != "reserved":
        return status
    try:
        send(content)
        status = "sent"
    except WebhookRejected:
        status = "failed"
    except Exception:
        return "unknown"

    def finish(root):
        path = root / "daily-notices" / f"{day}.json"
        history = read(path)
        history["messages"][key]["status"] = status
        write(path, history)
    transaction(finish)
    return status
