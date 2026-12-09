"""評価済みの値から日別の候補を決定する。利用台帳・配信履歴への書込みは行わない。"""

import json
from collections import defaultdict
from pathlib import Path

CONFIG = Path(__file__).resolve().parents[1] / "config/review-routes.json"


def decision(row, rule):
    status = row["status"]
    if status != "evaluated":
        if status == "insufficient":
            return {"state": "needs_review", "reason": "insufficient_source"}
        if status in ("failed", "system_error"):
            return {"state": "failed", "reason": row.get("reason")}
        return {"state": "unevaluated", "reason": row.get("reason") or status}
    result = row["result"]
    score = result[rule["axis"]]["score"]
    alternatives = [
        None if result[k]["score"] is None else result[k]["score"] >= v
        for k, v in rule.get("any_of", {}).items()
    ]
    if (score is not None and score < rule["minimum"]) or (
        alternatives and all(value is False for value in alternatives)
    ):
        return {"state": "below_threshold"}
    if score is None or (alternatives and True not in alternatives):
        return {"state": "needs_review", "reason": "missing_axis"}
    confidence = result["Q"]["score"]
    if confidence is None or confidence < rule["confidence"]:
        return {"state": "needs_review", "reason": "missing_Q" if confidence is None else "low_Q"}
    return {"state": "eligible"}


def preview(rows, policy=None):
    policy = json.loads(CONFIG.read_text()) if policy is None else policy
    rules = policy["routes"]
    limit = policy["limit"]
    if not 0 <= limit <= 10 or any(rule["slots"] < 0 for rule in rules.values()):
        raise ValueError("経路の割当が不正です")
    if sorted(policy["ranking"]) != sorted(
        ("axis_desc", "Q_desc", "first_candidate_date_asc", "id_asc")
    ):
        raise ValueError("経路内の順位規則が不正です")
    for order in ("initial_order", "overflow_order"):
        if sorted(policy[order]) != sorted(rules):
            raise ValueError("経路の順序が不正です")
    by_day = defaultdict(list)
    states = {}
    undated = []
    for row in rows:
        key = row["key"]
        states[key] = {name: decision(row, rule) for name, rule in rules.items()}
        important = states[key].get("important", {})
        if important.get("state") == "eligible":
            important["notice"] = "著者の主張が正しい場合の重要性。証明の正当性・新規性は未確認。"
        if any(item["state"] == "eligible" for item in states[key].values()):
            if row.get("digest_date"):
                by_day[row["digest_date"]].append(row)
            else:
                undated.append(key)
    delivery, carryover = [], []
    for date, group in sorted(by_day.items()):
        selected = set()

        def order(row, axis):
            values = dict(
                axis_desc=-row["result"][axis]["score"],
                Q_desc=-row["result"]["Q"]["score"],
                first_candidate_date_asc=row.get("first_candidate_date") or date,
                id_asc=row["key"],
            )
            return tuple(values[k] for k in policy["ranking"])

        queues = {
            name: sorted(
                (r for r in group if states[r["key"]][name]["state"] == "eligible"),
                key=lambda r: order(r, rule["axis"]),
            )
            for name, rule in rules.items()
        }
        for phase in ("initial_order", "overflow_order"):
            for name in policy[phase]:
                remaining = limit - len(selected)
                if phase == "initial_order":
                    remaining = min(remaining, rules[name]["slots"])
                for row in queues[name]:
                    if not remaining:
                        break
                    key = row["key"]
                    if key not in selected:
                        selected.add(key)
                        delivery.append(key)
                        remaining -= 1
        carryover.extend(sorted(r["key"] for r in group if r["key"] not in selected))
    return dict(
        policy_version=policy["version"],
        routes=states,
        delivery=delivery,
        carryover=carryover,
        undated=sorted(undated),
    )
