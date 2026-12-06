"""リクエスト単位の永続台帳。RPD は米国太平洋時間、TPM は入力トークン。"""

from datetime import timedelta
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
