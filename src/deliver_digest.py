"""配信予定を先に永続化し、不確定なWebhook呼び出しを再送しない。"""

import argparse
import json
from pathlib import Path

from daily_digest import build, units
from digest_history import read, write
from discord_sender import WebhookRejected, send_message
from history_branch import update
from summary_inputs import fingerprint


def path(root, day):
    return root / "deliveries" / (day + ".json")


def plan(root, digest, persist=False):
    day = digest["day"]
    reports = {p.stem: read(p) for p in (root / "deliveries").glob("*.json")}
    report = reports.get(day, {"day": day, "papers": {}})
    owners = {base: d for d, report_day in reports.items() for base in report_day["papers"]}
    rows = []
    header_used = False
    for paper in digest["papers"]:
        base = paper["base"]
        record = report["papers"].get(base)
        reason = paper["reason"]
        if record and (record["key"] != paper["key"] or record["selection_id"] != digest["selection_id"]):
            reason = "owned_by_other_selection"
        elif record:
            if reason == "ready" or all(p["status"] == "sent" for p in record["parts"]):
                reason = "saved_plan"
        elif base in owners:
            reason = "owned_by_other_day"
        elif reason == "ready" and len(report["papers"]) >= 10:
            reason = "daily_limit"
        elif reason == "ready":
            texts = list(paper["messages"])
            if not header_used:
                header = digest["header"]
                if units(header + "\n\n" + texts[0]) <= 2000:
                    texts[0] = header + "\n\n" + texts[0]
                else:
                    texts.insert(0, header)
                header_used = True
            record = {k: paper[k] for k in ("key", "position", "review_request", "summary_request")}
            record.update(selection_id=digest["selection_id"], parts=[
                dict(id=fingerprint([day, digest["selection_id"], base, i, text]),
                     content=text, status="planned" if persist else "unsent", attempts=0)
                for i, text in enumerate(texts)
            ])
            report["papers"][base] = record
        parts = record["parts"] if reason in ("saved_plan", "ready") else []
        if parts and all(part["status"] == "sent" for part in parts):
            reason = "already_sent"
        elif any(part["status"] == "unknown" for part in parts):
            reason = "unknown"
        rows.append(dict(key=paper["key"], base=base, reason=reason, parts=parts))
    if persist and report["papers"]:
        write(path(root, day), report)
    return dict(day=day, selection_id=digest["selection_id"], header=digest["header"],
                carryover=digest["carryover"], papers=rows)


def transition(root, day, base, index, unit_id, allowed, status):
    file = path(root, day)
    report = read(file)
    part = report["papers"][base]["parts"][index]
    if part["id"] != unit_id or part["status"] not in allowed:
        raise RuntimeError("送信履歴の競合を検出")
    part["status"] = status
    if status == "unknown":
        part["attempts"] += 1
    write(file, report)


def deliver(transaction, make_digest, send, save_preview, *, skip_known_unknown=False):
    """各transactionがリモートへの保存を完了した後だけ次の段階へ進む。"""
    preview = transaction(lambda root: plan(root, make_digest(root), persist=True))
    save_preview(preview)
    ok = True
    for paper in preview["papers"]:
        if paper["reason"] == "unknown":
            if not skip_known_unknown:
                ok = False
            continue
        for index, part in enumerate(paper["parts"]):
            if part["status"] == "sent":
                continue

            def set_status(allowed, status):
                transaction(lambda root: transition(root, preview["day"], paper["base"], index,
                                                    part["id"], allowed, status))
                part["status"] = status

            set_status(("planned", "failed"), "unknown")
            part["attempts"] += 1
            save_preview(preview)
            try:
                send(part["content"])
            except WebhookRejected:
                set_status(("unknown",), "failed")
                save_preview(preview)
                return False
            except Exception:
                save_preview(preview)
                return False
            set_status(("unknown",), "sent")
            save_preview(preview)
    return ok


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode", choices=("preview", "deliver"))
    p.add_argument("day")
    p.add_argument("selection_id")
    p.add_argument("--history", type=Path)
    p.add_argument("--output", type=Path, default=Path("daily-digest.json"))
    args = p.parse_args()

    def make_digest(root):
        return build(root, args.day, args.selection_id)

    def save(result):
        args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")

    if args.mode == "preview":
        save(plan(args.history, make_digest(args.history)))
        return 0
    return int(not deliver(lambda fn: update(Path.cwd(), False, fn), make_digest, send_message, save))


if __name__ == "__main__":
    raise SystemExit(main())
