"""利用枠を払い戻さず、予約キーを指定した管理操作だけを許可する。"""

from datetime import UTC, datetime
from digest_history import paper_path, read, write


def list_open(root):
    stop = root / "gemini-usage" / "control.json"
    if stop.exists():
        print("停止状態:", read(stop)["stop"])
    for path in sorted((root / "gemini-usage").glob("????-??-??.json")):
        for key, event in read(path)["requests"].items():
            if event["status"] == "reserved":
                print(
                    key,
                    datetime.fromtimestamp(event["timestamp"], UTC).isoformat(),
                    event["ids"],
                    event["model"],
                    "1 request,",
                    event["reserved_input"],
                    "input tokens",
                )


def manage(root, mode, key, now):
    if mode == "unlock":
        path = root / "gemini-usage" / "control.json"
        control = read(path)
        if not control["stop"] or control["stop"]["request"] != key:
            raise ValueError("停止キー不一致")
        control.setdefault("history", []).append(dict(control["stop"], unlocked_at=now.isoformat()))
        control["stop"] = None
        write(path, control)
        return
    for path in (root / "gemini-usage").glob("????-??-??.json"):
        ledger = read(path)
        event = ledger["requests"].get(key)
        if not event:
            continue
        if event["status"] != "reserved":
            raise ValueError("未確定予約のみ復旧可能")
        if event["mode"] == "persist":
            for identifier in event["ids"]:
                target = paper_path(root, identifier)
                doc = read(target)
                entry = doc["versions"]["1"]
                if entry.get("summary_request") != key or entry["summary_status"] != "reserved":
                    raise ValueError("予約と論文の状態が不一致")
                entry.update(
                    summary_status="pending",
                    manual_retry_credits=entry.get("manual_retry_credits", 0) + 1,
                )
                write(target, doc)
        event.update(status="released_unknown", recovered_at=now.isoformat(), reason="manual_recovery")
        write(path, ledger)
        return
    raise ValueError("該当予約なし")
