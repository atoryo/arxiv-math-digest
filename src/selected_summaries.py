"""保存評価から対象日の配信順を固定し、選出版だけをAbstract要約に渡す。"""

import argparse
import json
import os
from collections import Counter
from datetime import UTC, date, datetime
from pathlib import Path

import independent_review
import review_routes
import summary_inputs
from digest_history import paper_path, read, write
from evaluate_research import load_history
from gemini_summary import CONFIG as GEMINI
from history_branch import git, update
from math_quality import QualityError, prepare
from research_screen import PROFILE
from review_sample import REGRESSION
from secondary_review import CONFIG as REVIEW, cache_identity, candidates, digest
from summary_transient import retry_history
from summarize import SMOKE_MODEL, execute, selected_state


def selection(data, reviews, data_commit, review_commit, digest_date, cfg, ids=(), *, previous=None):
    """現契約のキャッシュを読み、未評価・失敗に点数を与えず日別経路を適用する。"""
    profile = json.loads(PROFILE.read_text())
    settings = json.loads(REVIEW.read_text())
    settings.update(
        method_version=independent_review.METHOD,
        legacy_output_budget=settings["output_tokens_per_paper"],
        output_tokens_per_paper=settings["independent_output_tokens_per_paper"],
    )
    rows, sources = candidates(data, profile, settings, data_commit, SMOKE_MODEL, ids)
    wanted = set(ids)
    if wanted - {row["key"] for row in rows}:
        raise ValueError("対象母集団に存在しない版付きIDです")
    indexed = {}
    for row in rows:
        if row.get("digest_date") != digest_date or (wanted and row["key"] not in wanted):
            continue
        saved = load_history(reviews, row)
        if saved.get("status") == "evaluated":
            result = saved["result"]
            row.update(status="evaluated", result=result, request_id=saved["request_id"])
        elif saved:
            row["status"] = saved["status"]
        indexed[row["key"]] = row
    preview = review_routes.preview(indexed.values())

    def target(key):
        row = indexed[key]
        meta = read(paper_path(data, row["arxiv_id"]))["versions"][str(row["version"])]["metadata"]
        return dict(
            key=key,
            arxiv_id=row["arxiv_id"],
            version=row["version"],
            source=summary_inputs.source(meta, cfg),
            review_key=row["cache_key"],
            review_request=row["request_id"],
        )

    manifest = dict(
        data_commit=data_commit,
        review_commit=review_commit,
        digest_date=digest_date,
        policy_version=preview["policy_version"],
        review_status=dict(Counter(r["status"] for r in indexed.values())),
        selected=[target(k) | {"position": n} for n, k in enumerate(preview["delivery"], 1)],
        carryover=[target(k) for k in preview["carryover"]],
    )
    if previous is None:
        return manifest | {"selection_id": summary_inputs.fingerprint(manifest)}

    # 採点結果は現在の経路判定だけで決める。旧選出の要約入力は別に照合する。
    identity = cache_identity(profile, settings, SMOKE_MODEL)
    selected = {p["key"]: p for p in manifest["selected"]}
    fallback, holds = [], {}
    for group in previous:
        keep = []
        for paper in group["selected"]:
            key = paper["key"]
            row = indexed.get(key)
            if row and row["status"] == "evaluated" and key not in selected:
                continue
            reason = None
            if not row or key not in sources:
                reason = "missing_input"
            else:
                frozen = paper["source"]
                primary = frozen["primary_category"]
                original = dict(sources[key], primary_category=primary)
                meta = read(paper_path(data, paper["arxiv_id"]))["versions"][str(paper["version"])]["metadata"]
                if dict(summary_inputs.source(meta, cfg), primary_category=primary) != frozen:
                    reason = "source_changed"
                elif (primary is not None and primary != meta.get("primary_category")
                      and selected_state(reviews, cfg, paper)[0] != "reused"):
                    # 既知の主カテゴリの訂正は補完とは区別する。既存の完成要約のみ照合可能。
                    reason = "source_changed"
                elif group["policy_version"] != manifest["policy_version"]:
                    reason = "contract_changed"
                elif paper["review_key"] not in (row["cache_key"], digest([digest(original), *identity])):
                    reason = "contract_changed"
            if key in selected:
                # 再選出時も、先行して完成した要約は固定入力のまま利用。採点参照・順位は現行。
                if (not reason and selected[key]["source"] != frozen
                        and selected_state(reviews, cfg, paper)[0] == "reused"):
                    selected[key]["source"] = frozen
            elif reason:
                holds[key] = dict(reason=reason, selection_id=group["selection_id"])
            else:
                keep.append(paper)
        if keep:
            fallback.append(dict(group, selected=keep))
    return manifest | {"selection_id": summary_inputs.fingerprint(manifest)}, fallback, holds


def inspect(root, manifest, cfg, now=None):
    """現在の要約履歴を読む。単一論文の初回予約見積もりを共有台帳の利用前に返す。"""
    papers = []
    now = now or datetime.now(UTC)
    history = retry_history(root, now)
    for target in manifest["selected"]:
        status, item, grade = selected_state(root, cfg, target, now, history)
        entry = read(paper_path(root, target["arxiv_id"]))["versions"]["1"]
        budget = 0
        if status == "pending":
            try:
                protected, _ = prepare([item])
                options = cfg["models"][SMOKE_MODEL] | cfg["priority_options"].get(grade, {})
                budget = summary_inputs.estimate(
                    json.dumps(protected, ensure_ascii=False), options.get("detail", "")
                )
                if budget > options["input_limit"]:
                    status = "input_limit"
            except QualityError as exc:
                status = str(exc)
        papers.append(
            dict(
                key=target["key"],
                position=target["position"],
                summary_request=entry.get("summary_request"),
                status=status,
                last_status=entry["summary_status"],
                failure=entry.get("summary_failure"),
                reserved_input_estimate=budget,
            )
        )
    pending = [p for p in papers if p["status"] == "pending"]
    return dict(
        selection=manifest,
        papers=papers,
        reused=sum(p["status"] == "reused" for p in papers),
        planned_requests=len(pending),
        planned_input=sum(p["reserved_input_estimate"] for p in pending),
    )


def persist(root, manifest):
    path = root / "summary-selections" / manifest["digest_date"] / (manifest["selection_id"] + ".json")
    write(path, manifest)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode", choices=("plan", "summarize"))
    p.add_argument("data", type=Path)
    p.add_argument("reviews", type=Path)
    p.add_argument("history", type=Path, help="現在の要約履歴（plan用）")
    p.add_argument("--date", type=date.fromisoformat, required=True)
    p.add_argument("--fixed-twelve", action="store_true")
    args = p.parse_args()
    cfg = json.loads(GEMINI.read_text())
    manifest = selection(
        args.data,
        args.reviews,
        git(args.data, "rev-parse", "HEAD"),
        git(args.reviews, "rev-parse", "HEAD"),
        str(args.date),
        cfg,
        REGRESSION if args.fixed_twelve else (),
    )
    status = 0
    if args.mode == "plan":
        report = inspect(args.history, manifest, cfg)
    else:
        code = Path.cwd()
        update(code, False, lambda root: persist(root, manifest))
        status = execute(
            "persist", cfg, code, selection=manifest, max_papers=max(1, len(manifest["selected"]))
        )
        report = update(code, True, lambda root: inspect(root, manifest, cfg))
        status = int(bool(status or report["reused"] != len(manifest["selected"])))
    output = json.dumps(report, ensure_ascii=False, indent=2)
    Path("selected-summaries.json").write_text(output + "\n")
    overview = f"対象日 {args.date}、選出 {len(manifest['selected'])} 件、要約済み {report['reused']} 件、初回予約見積もり {report['planned_requests']} 回・入力 {report['planned_input']}。"
    print(overview)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            print(
                overview,
                *(f"- {p['position']}. {p['key']}　{p['status']}" for p in report["papers"]),
                sep="\n\n",
                file=f,
            )
    return status


if __name__ == "__main__":
    raise SystemExit(main())
