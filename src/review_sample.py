"""旧採点を含まない独立読解用の標本を固定コミットから作成する。"""

import argparse
import json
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


def sample(data, profile, commit, holdout_date=None, maximum=12, seed="holdout-1"):
    if holdout_date is None:
        if commit != FIXED:
            raise ValueError("回帰標本は指定の固定コミットを使用してください")
        keys = REGRESSION
    else:
        if holdout_date == date(2026, 12, 7) or maximum < 1:
            raise ValueError("別の初回観測日と正の件数を指定してください")
        keys = []
        for row in screen(data, profile, commit)["papers"]:
            key = f"{row['arxiv_id']}v{row['version']}"
            if key in REGRESSION or row["missing"]:
                continue
            stamp = read(paper_path(data, row["arxiv_id"])).get("first_seen_at")
            if (
                stamp
                and datetime.fromisoformat(stamp).astimezone(ZoneInfo("Asia/Tokyo")).date()
                == holdout_date
            ):
                keys.append(key)
        keys = sorted(keys, key=lambda k: digest([seed, k]))[:maximum]
        if not keys:
            raise ValueError("この初回観測日の保留標本はありません")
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
        holdout_date=str(holdout_date) if holdout_date else None,
        seed=seed if holdout_date else None,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data", type=Path)
    parser.add_argument("--holdout-date", type=date.fromisoformat)
    parser.add_argument("--maximum", type=int, default=12)
    parser.add_argument("--output", type=Path, default=Path("independent-sample.json"))
    args = parser.parse_args()
    result = sample(
        args.data,
        json.loads(PROFILE.read_text()),
        git(args.data, "rev-parse", "HEAD"),
        args.holdout_date,
        args.maximum,
    )
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
