"""リクエスト単位の永続台帳。RPD は米国太平洋時間、TPM は入力トークン。"""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from digest_history import read, write

PACIFIC = ZoneInfo("America/Los_Angeles")


def day(now):
    return now.astimezone(PACIFIC).date()


def ledger(root, date):
    return root / "gemini-usage" / f"{date}.json"


def events(root, date):
    path = ledger(root, date)
    return read(path)["requests"] if path.exists() else {}


def prior(root, now):
    return list(events(root, day(now) - timedelta(days=1)).values()) + list(
        events(root, day(now)).values()
    )


def fits(history, limits, now, tokens):
    today = [e for e in history if e["day"] == str(day(now))]
    # 予約 push と送信の間に最大30秒を許容するため、直近90秒を確保する。
    recent = [e for e in history if e["timestamp"] >= now.timestamp() - 90]
    return (
        len(today) < limits["rpd"]
        and len(recent) < limits["rpm"]
        and tokens
        + sum(
            max(e["reserved_input"], e.get("tokens", {}).get("prompt_token_count") or 0) for e in recent
        )
        <= limits["tpm"]
    )


def put(root, date, key, value):
    records = events(root, date)
    records[key] = value
    write(ledger(root, date), {"requests": records})


def available_in(history, limits, now, tokens):
    """日次上限・単発上限なら None、短期制限なら最初に空くまでの秒数。"""
    if tokens > limits["tpm"] or sum(e["day"] == str(day(now)) for e in history) >= limits["rpd"]:
        return None
    if fits(history, limits, now, tokens):
        return 0
    for stamp in sorted({e["timestamp"] for e in history}):
        delay = stamp + 90.01 - now.timestamp()
        if delay > 0 and fits(history, limits, now + timedelta(seconds=delay), tokens):
            return delay
    return None


# #39では予約保存開始から送信前判定まで約1.88秒。履歴取得後にも5秒を確保する。
RESERVATION_MARGIN = 5
SEND_WINDOW = timedelta(seconds=30)
EXPIRATIONS = {"execution_deadline", "reservation_age", "clock_reversal", "pacific_boundary"}


class ReservationDeferred(Exception):
    """まだ予約していない。未着手のまま次回に繰り越す。"""


def check_start(now, remaining, reference=None):
    if remaining < RESERVATION_MARGIN:
        raise ReservationDeferred("time_deferred")
    # 予約後30秒未満での送信と、送信時点から30秒先の日付確認の両方を見込む。
    if day(now + 2 * SEND_WINDOW) != day(now) or (reference is not None and day(reference) != day(now)):
        raise ReservationDeferred("pacific_deferred")


def wait_stop(now, remaining, delay):
    """短期上限の解除を待っても予約できない場合は、待機前に理由を返す。"""
    try:
        check_start(now + timedelta(seconds=delay), remaining - delay, reference=now)
    except ReservationDeferred as exc:
        return "short_limit_deadline" if str(exc) == "time_deferred" else str(exc)
    return None


def expiration(event, now, remaining):
    if remaining <= 0:
        return "execution_deadline"
    age = now.timestamp() - event["timestamp"]
    if age < 0:
        return "clock_reversal"
    if age >= SEND_WINDOW.total_seconds():
        return "reservation_age"
    if str(day(now + SEND_WINDOW)) != event["day"]:
        return "pacific_boundary"
    return None


def valid_usage(event):
    """期限切れでも利用量に含めるため、計上に必要な情報を確認する。"""
    stamp = event.get("timestamp")
    if type(stamp) not in (float, int):
        return False
    try:
        date = day(datetime.fromtimestamp(stamp, UTC))
    except (ValueError, OverflowError, OSError):
        return False
    return (event.get("day") == str(date) and isinstance(event.get("model"), str)
            and bool(event["model"]) and type(event.get("reserved_input")) is int
            and event["reserved_input"] > 0 and event.get("tokens") == {})


def unsent_expiration(event, key, mode, identifier):
    """確定済みの送信前分岐だけを照合する。旧評価は呼出側で個別試行とも突合する。"""
    if not isinstance(event, dict) or not valid_usage(event):
        return False
    diagnostic = event.get("diagnostic")
    ids = event.get("ids")
    if not (isinstance(diagnostic, dict) and isinstance(ids, list)
            and all(isinstance(i, str) for i in ids)):
        return False
    try:
        if datetime.fromisoformat(event.get("finished_at")).tzinfo is None:
            return False
    except (TypeError, ValueError):
        return False
    if not (event.get("status") == "failed" and event.get("mode") == mode
            and event.get("reason") == diagnostic.get("reason") == "reservation_expired"
            and diagnostic.get("request_id") == key and identifier in ids
            and diagnostic.get("finish_reason", False) is None and diagnostic.get("issues") == []
            and diagnostic.get("retry_of") == event.get("retry_of")):
        return False
    if "request_sent" in event or "expiration_cause" in event or "reservation_version" in event:
        return (event.get("reservation_version") == 2 and event.get("request_sent") is False
                and isinstance(event.get("expiration_cause"), str)
                and event["expiration_cause"] in EXPIRATIONS)
    # 旧コードで確認できた形式は二次評価のみ。要約の旧記録は自動判定しない。
    return mode == "research_review" and "outcomes" in diagnostic
