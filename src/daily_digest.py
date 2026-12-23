"""保存済みの選出順・要約・二次評価からDiscord用の日本語本文を作る。"""

import json
import re
from datetime import date

from abstract_segments import segments
from digest_history import paper_path, read
from gemini_summary import CONFIG, classify
from history_branch import git
from summary_inputs import fingerprint, reusable


def units(text):
    return len(text.encode("utf-16-le")) // 2


def messages(header, target, summary, review):
    """論文を混在させず、長文は文境界で分割する。巨大な一文はリンクに誘導する。"""
    key = target["key"]
    link = f'<https://arxiv.org/abs/{key}>'
    label = f'{target["position"]}. {key} {link}'
    continuation = f'{key}（続き）'
    title = target["source"]["title"]
    if units(title) > 1200:
        title = "（長い原題はリンク先を参照）"
    blocks = [f"原題　{title}"]
    for name, value in [
        ("日本語概要（Abstractに基づく著者の主張）", summary["summary"]),
        ("研究関心との接点（AIによる評価）", review["rationale"]),
        ("未確認事項", next(iter(summary["unknowns"]), None)),
    ]:
        if value:
            blocks.append(name)
            blocks.extend(s["text"] for s in segments(value))
    result = []
    current = "\n".join(filter(None, [header, label]))
    for block in blocks:
        if units(continuation + "\n" + block) > 2000:
            block = "（長い一文・数式は省略。上記の論文リンクを参照）"
        if units(current + "\n" + block) > 2000:
            result.append(current)
            current = continuation
        current += "\n" + block
    return [*result, current]


def load_selection(root, day, selection_id):
    if date.fromisoformat(day).isoformat() != day or not re.fullmatch("[0-9a-f]{64}", selection_id):
        raise ValueError("対象日または選出IDが不正です")
    m = read(root / "summary-selections" / day / (selection_id + ".json"))
    signature = fingerprint({k: v for k, v in m.items() if k not in ("schema_version", "selection_id")})
    if (signature != selection_id or m["selection_id"] != signature or m["digest_date"] != day
            or len(m["selected"]) > 10):
        raise ValueError("選出記録に不整合があります")
    seen = set()
    for position, target in enumerate(m["selected"], 1):
        base = target["arxiv_id"]
        if base in seen or position != target["position"] or target["key"] != base + "v1" or target["version"] != 1:
            raise ValueError("選出版または順序が不正です")
        seen.add(base)
    return m


def selected_review(root, target):
    rk, req = target["review_key"], target["review_request"]
    if not re.fullmatch("[a-f0-9]{64}", rk) or not re.fullmatch("[a-f0-9]{32}", req):
        raise ValueError("不正な評価参照")
    saved = read(root / "research-review-attempts" / rk / (req + ".json"))
    review = saved["result"]
    if (saved["status"], saved["cache_key"], saved["request_id"], saved["key"], review["arxiv_id"], review["version"]) != (
            "evaluated", rk, req, target["key"], target["arxiv_id"], 1):
        raise ValueError("評価の帰属が一致しません")
    return review


def build(root, day, selection_id, *, keys=None):
    m = load_selection(root, day, selection_id)
    if keys is not None:
        # 一部だけが送信計画に固定された旧選出から、対象外になった論文を再掲しない。
        m["selected"] = [p for p in m["selected"] if p["key"] in keys]
    cfg = json.loads(CONFIG.read_text())
    rows = []
    for target in m["selected"]:
        base = target["arxiv_id"]
        entry = read(paper_path(root, base))["versions"]["1"]
        row = dict(base=base, key=target["key"], position=target["position"], messages=[])
        rows.append(row)
        row["reason"] = entry.get("summary_failure") or entry["summary_status"]
        if entry["summary_status"] != "complete":
            continue
        item = target["source"]
        grade, _ = classify(item, cfg["rules"])
        live = entry["metadata"]
        # 要約契約は選出時のカテゴリを含む。後日のAtom補完は入力を変更しない。
        if (any(live.get(k) != item[k] for k in ("arxiv_id", "version", "title", "abstract"))
                or item["arxiv_id"] != base
                or item["version"] != target["version"] or not reusable(entry, item, cfg, grade)):
            row["reason"] = "summary_contract_mismatch"
            continue
        review = selected_review(root, target)
        req = target["review_request"]
        row.update(reason="ready", review_request=req, summary_request=entry["summary_result"]["request_id"])
        row["messages"] = messages("", target, entry["summary_result"]["content"], review)
    # 観測データの固定コミットでの累積保存数。対象日の新着数とは区別する。
    if not re.fullmatch("[0-9a-f]{40}", m["data_commit"]):
        raise ValueError("不正な観測コミット")
    observed = len(git(root, "ls-tree", "-r", "--name-only", m["data_commit"], "papers").splitlines())
    complete = sum(r["reason"] == "ready" for r in rows)
    notes = "、".join(f'{r["key"]} ({r["reason"]})' for r in rows if r["reason"] != "ready")
    header = (f'数学ダイジェスト　{day}（JST）\n観測時点の保存 {observed} 件・'
              f'二次評価完了 {m["review_status"].get("evaluated", 0)} 件・選出 {len(rows)} 件\n'
              f'要約完了 {complete} 件・未完了 {len(rows)-complete} 件・選出枠による繰越 {len(m["carryover"])} 件')
    if notes:
        header += "\n未掲載　" + notes
    return dict(day=day, selection_id=selection_id, header=header, papers=rows,
                carryover=[p["key"] for p in m["carryover"]])
