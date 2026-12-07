"""使い捨てのデータブランチ作業コピーに、観測結果と補完待ち状態を保存する。"""
import argparse
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

from arxiv_sources import Client, enrich
from fetch_math import EASTERN, SOURCE_ERRORS, collect
from recent_listing import URL, candidates

SCHEMA = 1
IDENTIFIER = re.compile(r"(?:\d{4}\.\d{4,5}|[a-zA-Z.-]+/\d{7})")


def read(path):
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or value.get("schema_version") != SCHEMA:
        raise ValueError(f"未対応の保存形式: {path.name}")
    return value


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(dict(value, schema_version=SCHEMA), ensure_ascii=False,
                               sort_keys=True, indent=2) + "\n", encoding="utf-8")


def paper_path(root, identifier):
    if not IDENTIFIER.fullmatch(identifier):
        raise ValueError("不正な保存 ID")
    number = identifier.split("/")[-1]
    return root / "papers" / number[:4] / (identifier.replace("/", "_") + ".json")


def observe(root, result, *, scheduled=False):
    """RSS 由来の事実を先に記録し、既に補完した版を再投入しない。"""
    now = result["retrieved_at"]
    observed_ids = set()
    new_ids = set()
    revised_ids = set()
    observed_versions = set()
    versions_with_rss_content = set()
    pending_versions = set()
    for paper in result["papers"]:
        identifier = paper["arxiv_id"]
        version = str(paper["version"])
        path = paper_path(root, identifier)
        observed_ids.add(identifier)
        key = (identifier, version)
        observed_versions.add(key)
        if paper["abstract"]:
            versions_with_rss_content.add(key)
        if paper["announcement_type"] in {"replace", "replace-cross"}:
            revised_ids.add(identifier)
        seen = paper["observed_at"]
        if path.exists():
            document = read(path)
        else:
            new_ids.add(identifier)
            document = dict(arxiv_id=identifier, versions={}, first_seen_at=seen,
                            last_seen_at=seen, last_absent_at=None)
        if document["arxiv_id"] != identifier:
            raise ValueError("論文 ID が保存先と不一致")
        document["first_seen_at"] = min(seen, document["first_seen_at"])
        document["last_seen_at"] = max(seen, document["last_seen_at"])
        entry = document["versions"].setdefault(version, dict(metadata=paper.copy(), announcements=[],
            metadata_status="pending", summary_status="pending", delivery_status="pending"))
        if paper["abstract"] and not entry["metadata"].get("abstract"):
            entry["metadata"]["abstract"] = paper["abstract"]
        announcement = dict(batch=result["feed_batch"], type=paper["announcement_type"],
                            source=paper["feed_url"], item_pub_date=paper["rss_item_pub_date"])
        if announcement not in entry["announcements"]:
            entry["announcements"].append(announcement)
        write(path, document)
        if entry["metadata_status"] == "pending":
            pending_versions.add(key)
            queue = root / "pending" / f"{path.stem}v{version}.json"
            if not queue.exists():
                write(queue, dict(arxiv_id=identifier, version=version, last_attempt_at=None))

    cursor_path = root / "cursor.json"
    cursor = read(cursor_path) if cursor_path.exists() else dict(last_success=None, last_batch=None)
    previous = cursor["last_success"]
    batch = result["feed_batch"]
    reasons = []
    if result["fetch_failed"]:
        reasons.append("rss_incomplete")
    if previous:
        interval = datetime.fromisoformat(now) - datetime.fromisoformat(previous)
        if interval > timedelta(days=1):
            reasons.append("observation_interval_over_24h")
        elif scheduled and interval > timedelta(minutes=90):
            reasons.append("scheduled_observation_interval_over_90m")
    if batch and cursor["last_batch"]:
        announcement_day = datetime.fromisoformat(batch).astimezone(EASTERN).date()
        last_day = datetime.fromisoformat(cursor["last_batch"]).astimezone(EASTERN).date()
        delta = announcement_day - last_day
        if delta.days not in (0, 1):
            reasons.append("announcement_day_discontinuity")
    # ギャップは後続の正常受信でも解消したとみなさない。
    if cursor.get("open_gap") and not result["fetch_failed"]:
        reasons.append("resumed_after_failure")
    gap = dict(start=previous, end=now, reasons=reasons, coverage="unknown") if reasons else None
    signatures = {f["url"]: f.get("items_sha256") for f in result["rss_feeds"]}
    feed_changed = signatures != cursor.get("signatures") or batch != cursor["last_batch"]
    if result["fetch_failed"]:
        batch_status = "unconfirmed"
    elif batch != cursor["last_batch"]:
        batch_status = "new"
    elif feed_changed:
        batch_status = "changed_content"
    else:
        batch_status = "repeat"
    event = dict(feed_changed=feed_changed, batch_status=batch_status,
                 retrieved_at=now, rss_status=result["status"], batch=batch,
                 previous_batch=cursor["last_batch"], rss=result["rss_feeds"],
                 observed_items=len(result["papers"]), observed_papers=len(observed_ids),
                 first_seen_papers=len(new_ids), known_papers=len(observed_ids - new_ids),
                 revised_papers=len(revised_ids), observed_versions=len(observed_versions),
                 observed_versions_with_rss_content=len(versions_with_rss_content),
                 observed_versions_needing_atom=len(pending_versions),
                 duplicates=result["duplicates"], suspected_gap=gap, error_count=len(result["errors"]))
    cursor["open_gap"] = result["fetch_failed"]
    if not result["fetch_failed"]:
        cursor.update(last_success=now, last_batch=batch, signatures=signatures)
    cursor["listing_pending"] = bool(cursor.get("listing_pending") or gap)
    write(cursor_path, cursor)
    return event


def retry_pending(root, client, now):
    """古い試行を優先し、一度に最大50版を API で補完する。"""
    pending = [(p, read(p)) for p in sorted((root / "pending").glob("*.json"))]
    pending.sort(key=lambda pair: pair[1]["last_attempt_at"] or "")
    pending = pending[:50]
    records = []
    for path, task in pending:
        entry = read(paper_path(root, task["arxiv_id"]))["versions"][task["version"]]
        records.append(entry["metadata"].copy())
    source_failed = False
    try:
        enrich(client, records, fill_abstract=True)
    except SOURCE_ERRORS:
        source_failed = True
    succeeded = 0
    for (path, task), metadata in zip(pending, records, strict=True):
        if all(metadata[key] for key in ("abstract", "submitted_at", "updated_at", "primary_category", "authors")):
            target = paper_path(root, task["arxiv_id"])
            document = read(target)
            document["versions"][task["version"]].update(metadata=metadata, metadata_status="complete")
            write(target, document)
            path.unlink()
            succeeded += 1
        else:
            write(path, dict(task, last_attempt_at=now))
    failure_count = len(records) - succeeded
    return dict(attempted=len(records), succeeded=succeeded, failure_count=failure_count,
                failed=source_failed or failure_count > 0,
                remaining=sum(1 for _ in (root / "pending").glob("*.json")))


def run(root, client=None, *, scheduled=False, report=None):
    client = client or Client()
    result = collect(datetime.now(UTC).date(), True, client, mode="latest", observation_only=True)
    event = observe(root, result, scheduled=scheduled)
    now = result["retrieved_at"]
    event["metadata_retry"] = retry_pending(root, client, now)
    listing_failed = False
    cursor = read(root / "cursor.json")
    event["recent_listing"] = dict(unmatched=None, failed=False)
    if cursor["listing_pending"] and not result["fetch_failed"]:
        unresolved = 0
        try:
            for identifier in candidates(client):
                target = paper_path(root, identifier)
                if target.exists():
                    continue
                path = root / "listing-candidates" / target.parent.name / target.name
                if not path.exists():
                    write(path, dict(arxiv_id=identifier, source=URL, observed_at=datetime.now(UTC).isoformat(),
                                     public_at=None, version=None, rss_batch=None))
                unresolved += 1
        except SOURCE_ERRORS:
            listing_failed = True
        cursor["listing_pending"] = listing_failed
        write(root / "cursor.json", cursor)
        event["recent_listing"] = dict(unmatched=unresolved, failed=listing_failed)
    event["listing_pending"] = cursor["listing_pending"]
    if report is not None:
        report(event)
    stamp = datetime.fromisoformat(now).strftime("%Y%m%dT%H%M%S%fZ")
    path = root / "runs" / now[:7] / f"{stamp}.json"
    if path.exists():
        raise ValueError("観測履歴のキーが衝突")
    write(path, event)
    print(f"RSS {event['rss_status']}、観測 {event['observed_items']} 件、補完待ち {event['metadata_retry']['remaining']} 件")
    return result["fetch_failed"] or event["metadata_retry"]["failed"] or listing_failed


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    # 2 は保存可能な取得障害。保存形式・I/O 例外は 1 で中断する。
    raise SystemExit(2 if run(args.root) else 0)
