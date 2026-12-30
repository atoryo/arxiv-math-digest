"""保存済み初版要約の台帳から一時障害の再試行可否を復元する。台帳には書き込まない。"""

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from digest_history import read
from summary_budget import day, unsent_expiration

TRANSIENT = {"http_503", "http_504"}
DAILY_LIMIT = 3
COOLDOWN = timedelta(hours=1)
RETRY_WINDOW = timedelta(days=7)


@dataclass
class Attempts:
    transient_failures: int = 0
    first_failure: datetime | None = None
    last_failure: datetime | None = None
    reservations_today: int = 0

    expired_key: str | None = None
    expired_contract: str | None = None

    def hold_reason(self, entry):
        if entry["summary_status"] != "failed":
            return None
        reason = entry.get("summary_failure")
        if reason in ("api_timeout", "transport_error"):
            return "api_unknown"
        if reason == "reservation_expired":
            result = entry.get("summary_result") or {}
            if not (isinstance(result, dict) and self.expired_key and self.expired_contract
                    and self.expired_key == entry.get("summary_request") == result.get("request_id")
                    and self.expired_contract == result.get("input_contract_hash")
                    and result.get("content") is None and result.get("request_tokens") == {}
                    and type(entry.get("summary_attempts")) is int and entry["summary_attempts"] >= 1):
                return "reservation_unverified"
        return None

    def at_quality_limit(self, entry, limit):
        # summary_attempts は未確定予約を含む従来の総数。確定済み一時障害だけを区別する。
        charged = entry.get("summary_attempts", 0)
        if self.transient_failures > charged:
            raise ValueError("要約試行数と一時障害台帳が一致しません")
        return charged - self.transient_failures >= limit + entry.get("manual_retry_credits", 0)

    def blocked(self, now):
        if self.first_failure is None:
            return None
        if now >= self.first_failure + RETRY_WINDOW:
            return "transient_window_expired"
        if self.reservations_today >= DAILY_LIMIT:
            return "transient_daily_limit"
        if now < self.last_failure + COOLDOWN:
            return "transient_cooldown"
        return None


def reservation_order(pair):
    stamp = pair[1].get("timestamp")
    return stamp if type(stamp) in (float, int) else float("inf")


def retry_history(root, now):
    """1トランザクションにつき一度集計し、予約直前にも同じ条件を適用する。"""
    history = defaultdict(Attempts)
    today = str(day(now))
    for path in sorted((root / "gemini-usage").glob("????-??-??.json")):
        records = ((k, e) for k, e in read(path)["requests"].items() if e.get("mode") == "persist")
        for key, event in sorted(records, key=reservation_order):
            ids = event.get("ids")
            if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
                raise ValueError("要約予約の対象を確認できません")
            for identifier in set(ids):
                state = history[identifier]
                if path.stem == today:
                    state.reservations_today += 1
                state.expired_key = state.expired_contract = None
                if event.get("status") == "success":
                    state.first_failure = state.last_failure = None
                elif event.get("status") == "failed":
                    if event.get("reason") in TRANSIENT:
                        state.transient_failures += 1
                    elif unsent_expiration(event, key, "persist", identifier):
                        # 待機・日次制限を共有する。未送信でも累積予約数からは割り引かない。
                        contracts = event.get("input_contract_hashes")
                        contract = contracts.get(identifier) if isinstance(contracts, dict) else None
                        if path.stem != event.get("day") or not isinstance(contract, str) or not contract:
                            continue
                        state.expired_key = key
                        state.expired_contract = contract
                    else:
                        continue
                    finished = max(datetime.fromisoformat(event["finished_at"]),
                                   datetime.fromtimestamp(event["timestamp"], UTC))
                    state.first_failure = state.first_failure or finished
                    state.last_failure = finished
    return history
