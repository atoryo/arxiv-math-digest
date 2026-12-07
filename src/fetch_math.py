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


EASTERN = ZoneInfo("America/New_York")
SOURCE_ERRORS = (ValueError, TypeError, OverflowError, ParseError, requests.RequestException)


def overlaps_announcement_day(stamp, start, end):
    """告知の東部暦日が対象期間と重なるかを判定する。公開時刻は推定しない。"""
    day = stamp.astimezone(EASTERN).date()
    midnight = datetime.combine(day, time.min, EASTERN)
    return midnight < end and start < midnight + timedelta(days=1)


def collect(day, revisions=False, client=None, *, mode="period", xml_dir=None, observation_only=False):
    if mode not in ("period", "latest"):
        raise ValueError("不明な取得モード")
    client = client or Client()
    start, end = period(day)
    records = {}
    diagnostics = []
    report = dict(schema_version=2, mode=mode,
                  period_start=start.isoformat() if mode == "period" else None,
                  period_end_exclusive=end.isoformat() if mode == "period" else None,
                  duplicates=0, include_revisions=revisions, feed_batch=None, errors=[],
                  rss_feeds=diagnostics, period_coverage="unknown" if mode == "period" else "not_applicable",
                  coverage_note="最新RSSの観測。個別の一般公開時刻と期間内の網羅性は未確認。")
    status = "empty"
    if xml_dir:
        xml_dir.mkdir(parents=True, exist_ok=True)

    def add_items(items, info):
        for index, item in enumerate(items, 1):
            try:
                paper = parse_item(item)
            except SOURCE_ERRORS as error:
                report["errors"].append(f"{info['url']} item {index}: {error}")
                continue
            if not any(c.startswith("math.") for c in paper["categories"]):
                continue
            if not revisions and (paper["announcement_type"] not in ("new", "cross") or paper["version"] != 1):
                continue
            paper.update(announcement_date=info["announcement_date"], observed_at=info["observed_at"],
                         feed_url=info["url"], public_time_basis="実公開時刻の証拠なし")
            key = paper["arxiv_id"]
            if observation_only:
                key = (key, paper["version"], paper["announcement_type"], info["url"])
            if key in records:
                report["duplicates"] += 1
                if records[key]["version"] >= paper["version"]:
                    continue
            records[key] = paper

    try:
        batch, items, info = feed(client, "math", diagnostics, xml_dir)
        report["feed_batch"] = batch.isoformat()
        if mode == "period" and not overlaps_announcement_day(batch, start, end):
            status = "out_of_period"
        else:
            if len(items) < 2000:
                add_items(items, info)
            else:
                aggregate = info
                for suffix in MATH:
                    try:
                        other_batch, subset, info = feed(client, "math." + suffix, diagnostics, xml_dir)
                        if other_batch != batch or len(subset) >= 2000:
                            raise SourceError("カテゴリ別 RSS のバッチ不一致または上限到達")
                        add_items(subset, info)
                    except SOURCE_ERRORS as error:
                        report["errors"].append(f"math.{suffix}: {error}")
                if observation_only and report["errors"]:
                    # カテゴリ別取得が部分失敗でも、受信済みの全体 RSS を保持する。
                    add_items(items, aggregate)
            if records:
                status = "success" if mode == "latest" else "coverage_unknown"
                if not observation_only:
                    enrich(client, records.values())
            elif observation_only and items:
                status = "success"
    except SOURCE_ERRORS as error:
        report["errors"].append(str(error))
    if report["errors"]:
        status = "partial" if records else "failed"
    now = datetime.now(UTC).isoformat()
    for record in records.values():
        record["retrieved_at"] = now
    return dict(report, status=status, retrieved_at=now, fetch_failed=status in ("partial", "failed"),
                count=len(records), papers=list(records.values()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("latest", "period"), default="latest")
    parser.add_argument("--xml-dir", type=Path, help="診断用 RSS 原文の保存先")
    parser.add_argument("--date", type=date.fromisoformat, help="終了日の YYYY-MM-DD（日本時間）")
    parser.add_argument("--include-revisions", action="store_true")
    parser.add_argument("--output", type=Path, default=Path("arxiv-math.json"))
    args = parser.parse_args()
    if args.mode == "latest" and args.date:
        parser.error("--date は --mode period で指定してください")
    now = datetime.now(JST)
    day = args.date or (now - timedelta(hours=9)).date()
    report = collect(day, args.include_revisions, mode=args.mode, xml_dir=args.xml_dir)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"{report['mode']} {report['status']}: 取得 {report['count']} 件、重複 {report['duplicates']} 件、エラー {report['errors']}")
    return int(report["fetch_failed"])


if __name__ == "__main__":
    raise SystemExit(main())
