"""一時リポジトリで JSON を更新し、検証済みの単一コミットを条件付きで公開する。"""
import argparse
import os
import subprocess
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

from digest_history import read, run

REF = "refs/heads/digest-data"


def git(directory, *args):
    return subprocess.check_output(["git", "-C", str(directory), *args], text=True).strip()


def update(code, dry_run=True, observer=run):
    remote = git(code, "ls-remote", "--refs", "origin", REF)
    base = remote.split()[0] if remote else None
    with TemporaryDirectory() as temp:
        data = Path(temp)
        git(data, "init", "-q")
        if base:
            git(code, "fetch", "--no-tags", "origin", REF)
            if git(code, "rev-parse", "FETCH_HEAD") != base:
                raise RuntimeError("データブランチが読み取り中に更新されました")
            git(data, "fetch", "--no-tags", str(code.resolve()), base)
            files = git(data, "ls-tree", "-r", "FETCH_HEAD").splitlines()
            if any(not line.startswith("100644 blob ") for line in files):
                raise ValueError("通常のデータファイル以外を検出")
            git(data, "checkout", "-q", "--detach", "FETCH_HEAD")
            # 未知の既存ブランチを新規データストアとして初期化しない。
            read(data / "cursor.json")
        failed = observer(data)
        git(data, "add", "-A")
        if git(data, "diff", "--cached", "--name-only"):
            git(data, "-c", "user.name=github-actions[bot]", "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
                "commit", "-qm", "数学論文の観測・補完履歴を更新")
            commit = git(data, "rev-parse", "HEAD")
            if not dry_run:
                git(code, "fetch", "--no-tags", str(data), commit)
                # commit は base の直系の子（初回は親なし）。読取時の先端と一致する場合だけ更新。
                git(code, "push", f"--force-with-lease={REF}:{base or ''}", "origin", f"{commit}:{REF}")
        return failed


def write_summary(path, event):
    rss = {"success": "正常", "empty": "正常な空フィード", "partial": "部分失敗", "failed": "取得失敗"}
    batches = {"new": "新しいバッチ", "repeat": "同一バッチの再観測",
               "changed_content": "同一告知日時で内容が変化", "unconfirmed": "未確認"}
    retry = event["metadata_retry"]
    gap = event["suspected_gap"]
    listing = event["recent_listing"]
    lines = [
        "## arXiv 数学の観測",
        "",
        f"- 観測日時（UTC） {event['retrieved_at']}",
        f"- RSS の告知バッチ {event['batch'] or '不明'}（{batches[event['batch_status']]}）",
        f"- RSS 取得状態 {rss[event['rss_status']]}（エラー {event['error_count']} 件）",
        f"- 観測論文 {event['observed_papers']} 件（初回 {event['first_seen_papers']} 件、"
        f"既知 {event['known_papers']} 件、改訂告知あり {event['revised_papers']} 件）",
        f"- RSS から取り込んだ版 {event['observed_versions']} 件（タイトル・概要・カテゴリあり "
        f"{event['observed_versions_with_rss_content']} 件、取り込み時点の Atom 補完待ち "
        f"{event['observed_versions_needing_atom']} 件、重複項目 {event['duplicates']} 件）",
        f"- Atom 補完（版単位） 試行 {retry['attempted']} 件、成功 {retry['succeeded']} 件、"
        f"失敗 {retry['failure_count']} 件、残り {retry['remaining']} 件",
        "- 個別論文の実公開時刻と観測期間の網羅性は未確認です。",
    ]
    if gap:
        lines.append(f"- 取得漏れの可能性 {', '.join(gap['reasons'])}")
    if listing["unmatched"] is not None:
        result = "部分失敗" if listing["failed"] else "照合完了"
        lines.append(f"- recent 一覧 {result}、RSS 履歴との未照合候補 {listing['unmatched']} 件")
    if event["listing_pending"]:
        lines.append("- recent 一覧との照合を次回以降に繰り越します。")
    append_summary(path, "\n".join(lines) + "\n")


def append_summary(path, text):
    if path:
        with Path(path).open("a", encoding="utf-8") as output:
            output.write(text)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="digest-data に履歴を反映")
    args = parser.parse_args()
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    observer = partial(run, scheduled=os.environ.get("GITHUB_EVENT_NAME") == "schedule",
                       report=partial(write_summary, summary) if summary else None)
    try:
        failed = update(Path.cwd(), dry_run=not args.write, observer=observer)
    except Exception:
        message = ("永続保存失敗。Git の結果と digest-data の先端を確認してください。"
                   if args.write else "dry-run 失敗。Actions のログを確認してください。")
        print(f"::error::{message}", flush=True)
        append_summary(summary, f"\n- {message}\n")
        raise
    message = "永続保存完了（digest-data）" if args.write else "dry-run 完了（リモートへの書き込みなし）"
    append_summary(summary, f"\n- {message}\n")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
