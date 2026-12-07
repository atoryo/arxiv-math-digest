"""保存済みの論文を読み取り、研究関心との関連性と根拠を JSON に出力する。"""

import argparse
import hashlib
import html
import json
import re
import unicodedata
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

PROFILE = Path(__file__).resolve().parents[1] / "config/research-profile.json"
METHOD = "research-screen-1"


def normalize(text):
    text = unicodedata.normalize("NFKC", text or "").casefold()
    text = re.sub(r"\\(?:mathrm|text|mathit|operatorname)\{([^{}]+)\}", r"\1", text)
    text = re.sub(r"[{}$]", "", text)
    return " ".join(re.findall(r"[^\W_]+", text))


def matches(phrase, normalized):
    return f" {normalize(phrase)} " in normalized


def validate_profile(cfg):
    if not 0 < cfg["candidate_threshold"] <= cfg["strong_threshold"] <= 100:
        raise ValueError("閾値の範囲が不正です")
    if cfg["candidate_limit"] < 0 or cfg["audit_size"] < 0 or not cfg["version"]:
        raise ValueError("上限・バージョンを確認してください")
    names = set()
    for field in cfg["fields"]:
        if field["name"] in names or not 0 < field["weight"] <= 100:
            raise ValueError("分野名または重みが不正です")
        names.add(field["name"])
        phrases = list(field["terms"])
        for group in field["cooccurrences"]:
            if len(set(map(normalize, group))) < 2:
                raise ValueError("共起条件には異なる概念が必要です")
            phrases.extend(group)
        if not all(map(normalize, phrases)):
            raise ValueError("空の用語は指定できません")


def evaluate(meta, cfg):
    """最も強い内容上の証拠に、カテゴリ・著者の弱い手掛かりを各一度加える。"""
    texts = {k: f" {normalize(meta.get(k))} " for k in ("title", "abstract")}
    categories = sorted(
        set(meta.get("categories") or [])
        | ({meta["primary_category"]} if meta.get("primary_category") else set())
    )
    related_categories = set()
    hits = []
    for field in cfg["fields"]:
        related_categories.update(set(categories) & set(field["categories"]))
        for location, text in texts.items():
            terms = [t for t in field["terms"] if matches(t, text)]
            groups = [g for g in field["cooccurrences"] if all(matches(t, text) for t in g)]
            if terms or groups:
                points = field["weight"] if location == "title" else field["weight"] * 85 // 100
                hits.append(
                    dict(
                        field=field["name"],
                        location=location,
                        points=points,
                        terms=terms,
                        cooccurrences=groups,
                    )
                )
    primary = meta.get("primary_category")
    category_points = 8 if primary in related_categories else 4 if related_categories else 0
    authors = {normalize(a) for a in meta.get("authors") or []}
    matched_authors = [a for a in cfg["watch_authors"] if normalize(a) in authors]
    content_points = max((h["points"] for h in hits), default=0)
    author_points = 15 if matched_authors else 0
    missing = [k for k in texts if not normalize(meta.get(k))]
    if not categories:
        missing.append("categories")
    return dict(
        score=min(100, content_points + category_points + author_points),
        missing=missing,
        title=meta.get("title"),
        categories=categories,
        fields=sorted({h["field"] for h in hits}),
        evidence=hits,
        points=dict(content=content_points, category=category_points, author=author_points),
        matched_categories=sorted(related_categories),
        matched_authors=matched_authors,
    )


def initial_reason(identifier, entry):
    meta = entry["metadata"]
    types = {a["type"] for a in entry["announcements"]}
    if not types & {"new", "cross"}:
        return "no_initial_announcement"
    categories = set(meta.get("categories") or [])
    if meta.get("primary_category"):
        categories.add(meta["primary_category"])
    if categories and not any(c.startswith("math.") for c in categories):
        return "outside_math"
    # 既存の要約選別と同じ保守的な年月判定。隣接月の cross は残す。
    date = meta.get("announcement_date")
    if "new" not in types and date:
        if "/" in identifier and int(date[:4]) > 2008:
            return "later_cross_listing"
        if re.fullmatch(r"\d{4}\.\d{4,5}", identifier):
            age = (
                (int(date[:4]) - 2000 - int(identifier[:2])) * 12 + int(date[5:7]) - int(identifier[2:4])
            )
            if age > 1:
                return "later_cross_listing"
    return None


def screen(root, cfg, snapshot=None):
    validate_profile(cfg)
    if not (root / "cursor.json").is_file():
        raise ValueError("観測履歴の cursor.json がありません")
    now = datetime.now(UTC).isoformat()
    rows, excluded = [], []
    for path in sorted((root / "papers").glob("*/*.json")):
        doc = json.loads(path.read_text(encoding="utf-8"))
        if doc["schema_version"] != 1:
            raise ValueError("未対応の論文保存スキーマ")
        identifier = doc["arxiv_id"]
        versions = doc["versions"]
        entry = versions.get("1")
        if entry is None:
            reason = (
                "revision_only"
                if all(v.isdigit() and int(v) > 1 for v in versions) and versions
                else "unknown_version"
            )
        else:
            if entry["metadata"].get("arxiv_id", identifier) != identifier:
                raise ValueError("保存された ID とメタデータが一致しません")
            if entry["metadata"]["version"] != 1:
                raise ValueError("保存された版とメタデータが一致しません")
            reason = initial_reason(identifier, entry)
        if reason:
            excluded.append(dict(arxiv_id=identifier, versions=sorted(versions), reason=reason))
            continue
        row = evaluate(entry["metadata"], cfg)
        if row["missing"]:
            group = "insufficient"
        elif row["score"] >= cfg["strong_threshold"]:
            group = "strong"
        elif row["score"] >= cfg["candidate_threshold"]:
            group = "borderline"
        else:
            group = "ordinary"
        rows.append(
            dict(
                arxiv_id=identifier,
                version=1,
                group=group,
                cross_only=all(a["type"] != "new" for a in entry["announcements"]),
                profile_version=cfg["version"],
                method_version=METHOD,
                evaluated_at=now,
                **row,
            )
        )
    rows.sort(key=lambda r: (-r["score"], r["arxiv_id"]))
    selected = 0
    for row in rows:
        eligible = row["group"] in ("strong", "borderline")
        row["over_limit"] = eligible and selected >= cfg["candidate_limit"]
        row["passed"] = row["group"] == "strong" or (eligible and not row["over_limit"])
        selected += int(row["passed"])
    rejected = [r for r in rows if not r["passed"] and r["group"] != "insufficient"]

    def sample_key(row):
        return hashlib.sha256(f"{cfg['audit_seed']}:{row['arxiv_id']}v1".encode()).digest()

    sample = [r["arxiv_id"] for r in sorted(rejected, key=sample_key)[: cfg["audit_size"]]]
    counts = Counter(r["group"] for r in rows)
    return dict(
        schema_version=1,
        profile_version=cfg["version"],
        method_version=METHOD,
        data_commit=snapshot,
        evaluated_at=now,
        profile=cfg,
        saved=len(rows) + len(excluded),
        evaluated=len(rows),
        excluded=excluded,
        counts={g: counts[g] for g in ("strong", "borderline", "ordinary", "insufficient")},
        selected=selected,
        strong_overflow=sum(r["over_limit"] and r["passed"] for r in rows),
        selected_categories=Counter(c for r in rows if r["passed"] for c in r["categories"]),
        selected_fields=Counter(f for r in rows if r["passed"] for f in r["fields"]),
        score_histogram=Counter(str(r["score"] // 10 * 10) for r in rows),
        audit_sample=sample,
        papers=rows,
    )


def summary(report):
    def escaped(value):
        return html.escape(str(value)).replace("|", "&#124;").replace("\n", " ")

    lines = [
        "## 研究関心による一次選別",
        f"データ版 `{report['data_commit']}`",
        f"保存 {report['saved']} 件、対象版 {report['evaluated']} 件、対象外 {len(report['excluded'])} 件。",
        f"有力 {report['counts']['strong']}、境界 {report['counts']['borderline']}、通常非選出 {report['counts']['ordinary']}、情報不足 {report['counts']['insufficient']}。",
        f"通過 {report['selected']} 件（上限超過の有力候補 {report['strong_overflow']} 件）。",
    ]
    for label, counts in [
        ("対象外の理由", Counter(r["reason"] for r in report["excluded"])),
        ("分野別通過", report["selected_fields"]),
        ("カテゴリ別通過", report["selected_categories"]),
        ("スコア分布（10点刻みの下端）", report["score_histogram"]),
    ]:
        lines += [
            "",
            f"**{label}**",
            "、".join(f"{escaped(k)} {v}" for k, v in counts.items()) or "該当なし",
        ]
    lines += ["", "### 評価対象の上位30件", "", "| ID | 原題 | スコア | 根拠 |", "|---|---|---:|---|"]
    for row in report["papers"][:30]:
        reasons = [
            f"{h['location']} " + ", ".join(h["terms"] + [" + ".join(g) for g in h["cooccurrences"]])
            for h in row["evidence"]
        ]
        reasons.extend(row["matched_categories"] + row["matched_authors"])
        lines.append(
            f"| {escaped(row['arxiv_id'])}v1 | {escaped(row['title'] or '未取得')} | {row['score']} | {escaped(' / '.join(reasons) or '一致なし')} |"
        )
    lines += ["", "**見落とし検証用の抜き取り（v1）**", ", ".join(report["audit_sample"]) or "該当なし"]
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data", type=Path)
    parser.add_argument("--profile", type=Path, default=PROFILE)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--summary", type=Path)
    parser.add_argument("--data-commit")
    args = parser.parse_args()
    for path in (args.output, args.summary):
        if path and path.resolve().is_relative_to(args.data.resolve()):
            parser.error("出力は読み取り専用のデータディレクトリの外に指定してください")
    result = screen(args.data, json.loads(args.profile.read_text()), args.data_commit)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if args.summary:
        args.summary.write_text(summary(result), encoding="utf-8")
