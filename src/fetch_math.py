"""数学論文の告知バッチを日本時間の日次レポートに変換する。"""
import argparse
import json
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from xml.etree.ElementTree import ParseError
from zoneinfo import ZoneInfo

import requests

from arxiv_sources import Client, MATH, RSS, SourceError, enrich, feed, parse_item

JST = ZoneInfo("Asia/Tokyo")


def period(day):
    end = datetime.combine(day, time(9), JST)
    return end - timedelta(days=1), end


def collect(day, revisions=False, client=None):
    client = client or Client()
    start, end = period(day)
    records = {}
    report = dict(schema_version=1, period_start=start.isoformat(), period_end_exclusive=end.isoformat(),
                  duplicates=0, include_revisions=revisions, feed_batch=None, errors=[],
                  coverage_note="RSS 告知バッチによる代用。個別の一般公開時刻・期間内の完全性は未確定。")
    try:
        batch, items = feed(client, "math")
        report["feed_batch"] = batch.isoformat()
        if not start <= batch < end:
            raise SourceError("最新 RSS は対象期間外。過去の保存バッチが必要です")
        sources = [("math", items)]
        if len(items) >= 2000:
            sources = []
            for suffix in MATH:
                category = "math." + suffix
                other_batch, subset = feed(client, category)
                if other_batch != batch or len(subset) >= 2000:
                    raise SourceError("カテゴリ別 RSS のバッチ不一致または上限到達")
                sources.append((category, subset))
        for category, items in sources:
            for item in items:
                paper = parse_item(item)
                if not any(c.startswith("math.") for c in paper["categories"]):
                    continue
                if not revisions and (paper["announcement_type"] not in ("new", "cross") or paper["version"] != 1):
                    continue
                paper.update(announcement_batch=batch.isoformat(), public_time_basis="RSS channel/pubDate",
                             feed_url=RSS + category)
                key = paper["arxiv_id"]
                if key in records:
                    report["duplicates"] += 1
                    if records[key]["version"] >= paper["version"]:
                        continue
                records[key] = paper
        enrich(client, records.values())
    except (ValueError, TypeError, OverflowError, ParseError, requests.RequestException) as error:
        report["errors"].append(str(error))
    now = datetime.now(UTC).isoformat()
    for record in records.values():
        record["retrieved_at"] = now
    return dict(report, retrieved_at=now, fetch_failed=bool(report["errors"]),
                count=len(records), papers=list(records.values()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", type=date.fromisoformat, help="終了日の YYYY-MM-DD（日本時間）")
    parser.add_argument("--include-revisions", action="store_true")
    parser.add_argument("--output", type=Path, default=Path("arxiv-math.json"))
    args = parser.parse_args()
    now = datetime.now(JST)
    day = args.date or (now - timedelta(hours=9)).date()
    report = collect(day, args.include_revisions)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"取得 {report['count']} 件、重複 {report['duplicates']} 件、エラー {report['errors']}")
    return int(report["fetch_failed"])


if __name__ == "__main__":
    raise SystemExit(main())
