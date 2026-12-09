"""旧採点を含まない独立読解用の標本を固定コミットから作成する。"""

import argparse
import json
from collections import Counter
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from abstract_segments import VERSION, segments
from digest_history import paper_path, read
from history_branch import git
from independent_review import METHOD, PROMPT, SYSTEM, Output
from research_screen import PROFILE, screen
from secondary_review import digest

FIXED = "bbe8b741b2ccb8193108ef9f5aedc21ebd03fcdd"
REGRESSION = tuple(
    "2612." + n + "v1"
    for n in "05994 06352 06353 06363 06389 06579 06709 06858 06927 07205 07621 07803".split()
)


def stratify(population, seed, quota):
    """層順に抽出し、残余抽出の母数は先行3層の採用後に数える。"""
    selected = set()
    audit = []
    layers = (
        ("passed", "一次選別通過"),
        ("nt_ag", "一次選別非通過かつ全カテゴリにmath.NTまたはmath.AGを含む"),
        ("other", "一次選別非通過かつ全カテゴリにmath.NT・math.AGを含まない"),
        ("remaining", "上記で抽出されなかった全論文"),
    )
    for name, condition in layers:
        pool = [
            key
            for key, layer in population.items()
            if key not in selected and (name == "remaining" or layer == name)
        ]
        chosen = sorted(pool, key=lambda key: digest([seed, name, key]))[:quota]
        selected.update(chosen)
        audit.append(
            dict(
                layer=name,
                condition=condition,
                population=len(pool),
                target=quota,
                count=len(chosen),
                shortfall=quota - len(chosen),
                ids=chosen,
            )
        )
    # 独立読解時に論文の並び順から抽出層を推定させない。
    return sorted(selected), audit


def holdout(data, profile, commit, observed_date, quota, seed):
    if observed_date == date(2026, 12, 7) or quota < 1:
        raise ValueError("別の初回観測日と正の層別目標数を指定してください")
    regression_ids = {key.rsplit("v", 1)[0] for key in REGRESSION}
    screened = screen(data, profile, commit)
    exclusions = Counter(r["reason"] for r in screened["excluded"])
    population = {}
    for row in screened["papers"]:
        identifier = row["arxiv_id"]
        if identifier in regression_ids:
            exclusions["regression_base_id"] += 1
            continue
        if row["missing"]:
            exclusions["insufficient_source"] += 1
            continue
        stamp = read(paper_path(data, identifier)).get("first_seen_at")
        if not stamp:
            exclusions["missing_first_seen"] += 1
            continue
        observed = datetime.fromisoformat(stamp)
        if observed.tzinfo is None:
            raise ValueError("初回観測日時にタイムゾーンがありません")
        if observed.astimezone(ZoneInfo("Asia/Tokyo")).date() != observed_date:
            exclusions["different_observation_date"] += 1
            continue
        layer = "other"
        if row["passed"]:
            layer = "passed"
        elif {"math.NT", "math.AG"}.intersection(row["categories"]):
            layer = "nt_ag"
        population[f"{identifier}v{row['version']}"] = layer
    keys, layers = stratify(population, seed, quota)
    return keys, dict(
        method="stratified-1",
        data_commit=commit,
        profile_hash=digest(profile),
        observation_date=str(observed_date),
        seed=seed,
        layers=layers,
        exclusions=dict(exclusions),
        eligible_population=len(population),
        exclusion_conditions=[
            "一次選別の新規数学論文条件を満たさない",
            "固定回帰標本と版なしIDが一致",
            "評価資料不足",
            "初回観測日の欠落または指定JST暦日と不一致",
        ],
    )


def sample(data, profile, commit, keys=None):
    if keys is None:
        if commit != FIXED:
            raise ValueError("回帰標本は指定の固定コミットを使用してください")
        keys = REGRESSION
    papers = []
    for key in keys:
        identifier, version = key.rsplit("v", 1)
        meta = read(paper_path(data, identifier))["versions"][version]["metadata"]
        papers.append(
            {
                k: meta[k]
                for k in ("arxiv_id", "version", "title", "primary_category", "categories", "abstract")
            }
            | {"abstract_segments": segments(meta["abstract"])}
        )
    return dict(
        data_commit=commit,
        method_version=METHOD,
        prompt_version=PROMPT,
        segment_version=VERSION,
        rubric=SYSTEM,
        generation_schema=Output.model_json_schema(),
        profile=profile,
        papers=papers,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data", type=Path)
    parser.add_argument("--holdout-date", type=date.fromisoformat)
    parser.add_argument("--per-layer", type=int, default=6)
    parser.add_argument("--audit", type=Path, default=Path("sample-audit.json"))
    parser.add_argument("--output", type=Path, default=Path("independent-sample.json"))
    args = parser.parse_args()
    profile = json.loads(PROFILE.read_text())
    commit = git(args.data, "rev-parse", "HEAD")
    keys = None
    if args.holdout_date:
        if args.audit.resolve() == args.output.resolve():
            parser.error("監査と独立評価の出力先を分けてください")
        keys, audit = holdout(
            args.data, profile, commit, args.holdout_date, args.per_layer, "holdout-1"
        )
        args.audit.write_text(json.dumps(audit, ensure_ascii=False, indent=2) + "\n")
    result = sample(args.data, profile, commit, keys)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
