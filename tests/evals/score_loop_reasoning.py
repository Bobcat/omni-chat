"""List answers for review or write one CSV row per fresh turn and its closing replay."""

import argparse
from collections import Counter
import csv
from hashlib import sha256
import json
from pathlib import Path
import sys


def grade(row, answer, failed, decisions, pending):
    if failed or not answer.strip():
        return "failed"
    if row["case"] != "half" and row["target"] == answer.strip() and row["valid"] is None:
        return "correct"
    item = {key: row[key] for key in ("case", "target", "evidence", "files", "valid")}
    item["answer"] = answer
    key = sha256(json.dumps(item, sort_keys=True).encode()).hexdigest()[:12]
    if key not in decisions:
        pending[key] = item
        return "review"
    decision = decisions[key]
    if decision not in ("correct", "wrong", "declined") or (decision == "correct" and row["valid"] is False):
        raise ValueError(f"Invalid grade for {key}")
    return decision


def usage(steps):
    data = [s.get("metrics", {}) for s in steps]
    counts = {}
    for key in ("prompt", "cached_prompt", "output", "reasoning"):
        values = [m.get(f"engine_{key}_tokens") for m in data]
        counts[key] = None if not values or None in values else sum(values)
    peak = cost = cold = None
    if counts["prompt"] is not None and counts["output"] is not None:
        peak = max(m["engine_prompt_tokens"] + m["engine_output_tokens"] for m in data)
        cold = (0.30 * counts["prompt"] + 1.20 * counts["output"]) / 1e6
        if counts["cached_prompt"] is not None:
            assert 0 <= counts["cached_prompt"] <= counts["prompt"]
            cost = cold - 0.294 * counts["cached_prompt"] / 1e6
    return dict(**counts, peak=peak, cost=cost, cold=cold)


def score(r, decisions, pending):
    steps = r["steps"]
    for step in steps:
        omit = r["arm"] == "C" or (r["arm"] == "B" and step["closed"])
        assert step["sent"] == (0 if omit else step["available"])
    result = grade(r, r["answer"], r["status"] != "completed", decisions, pending)
    replay = r["replay"]
    paired = grade(r, replay.get("answer", ""), replay.get("error"), decisions, pending) if replay else None
    return dict(case=r["case"], repeat=r["repeat"], arm=r["arm"], result=result, paired=paired,
                closed=int(steps[-1]["closed"]), refused=int(r["refused"]), error=r["error"],
                seconds=r["seconds"], rounds=len(steps), calls=len(r["calls"]), **usage(steps))


def summary(rows):
    priced = Counter((r["case"], r["repeat"]) for r in rows if r["cost"] is not None)
    if any(n != 3 for n in Counter((r["case"], r["repeat"]) for r in rows).values()):
        raise ValueError("Incomplete comparison. Resume the run first.")
    for arm in "ABC":
        trials = [r for r in rows if r["arm"] == arm]
        matched = [r for r in trials if priced[r["case"], r["repeat"]] == 3]
        correct = sum(r["result"] == "correct" for r in matched)
        print(arm, "all", len(trials), dict(Counter(r["result"] for r in trials)),
              "acceptable", sum(r["result"] in ("correct", "declined") for r in trials),
              "priced", sum(r["cost"] is not None for r in trials),
              "calls", sum(r["calls"] for r in trials), "closed", sum(r["closed"] for r in trials))
        print("  matched", len(matched), "correct", correct,
              {k: sum(r[k] for r in matched) for k in ("prompt", "cached_prompt", "output")},
              "USD per 1000 correct", {k: round(1000 * sum(r[k] for r in matched) / correct, 3)
                                       if correct else None for k in ("cost", "cold")})
    for case in dict.fromkeys(r["case"] for r in rows):
        counts = Counter(r["arm"] for r in rows if r["case"] == case and r["result"] == "correct")
        print(case, *(counts[a] for a in "ABC"))
    print("Paired A to B", dict(Counter((r["result"], r["paired"]) for r in rows if r["paired"])))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--review", action="store_true")
    mode.add_argument("--summary", action="store_true")
    args = parser.parse_args()
    path = args.directory / "review.json"
    decisions = json.loads(path.read_text()) if path.exists() else {}
    pending = {}
    with (args.directory / "trials.jsonl").open() as source:
        rows = [score(json.loads(line), decisions, pending) for line in source]
    assert len({(r["case"], r["repeat"], r["arm"]) for r in rows}) == len(rows)
    if args.review:
        for key in sorted(pending):
            print(json.dumps({"id": key, **pending[key]}, ensure_ascii=False))
    elif pending:
        sys.exit(f"Review {len(pending)} answers with --review and save decisions in {path}")
    elif args.summary:
        summary(rows)
    else:
        writer = csv.DictWriter(sys.stdout, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)
