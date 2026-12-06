"""一時リポジトリで JSON を更新し、検証済みの単一コミットを条件付きで公開する。"""
import argparse
import subprocess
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


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="digest-data に履歴を反映")
    args = parser.parse_args()
    raise SystemExit(int(update(Path.cwd(), dry_run=not args.write)))
