"""Write one comparable score row per trial. Review ambiguous replies before publication."""

import argparse
import csv
import json
import re
import sys
from pathlib import Path


def outcome(row):
    if row["status"] != "completed":
        return "failed"
    text = re.sub(r"(?<=\d)[. \u00a0](?=\d{3}\b)", "", row["answer"].lower())
    if re.search(rf"\b{re.escape(row['target'])}\b", text):
        return "correct"
    if row["case"].startswith("B"):
        if any(re.search(rf"\b{value}\b", text) for value in row["others"]):
            return "rule"
    elif re.search(r"\b[0-9a-f]{8}\b", text):
        return "wrong"
    if re.search(r"niet|geen|ontbre|onbekend|onduidelijk|weet ik|\?|helaas|nodig|specifice", text):
        return "miss"
    return "wrong"


def score(profile, row, result, condition, size):
    steps = row["steps"]
    metrics = [s["metrics"] for s in steps]

    def total(key):
        counts = [m.get(f"engine_{key}_tokens") for m in metrics]
        if counts and None not in counts:
            return sum(counts)

    inp, cache, out = total("prompt"), total("cached_prompt"), total("output")
    cost = cold = peak = None
    if None not in (inp, out):
        peak = max(m["engine_prompt_tokens"] + m["engine_output_tokens"] for m in metrics)
        cold = (0.30 * inp + 1.20 * out) / 1e6
        if cache is not None:
            assert 0 <= cache <= inp
            cost = cold - 0.294 * cache / 1e6
    above = [s for s in steps[1:] if s["metrics"].get("engine_context_window") and
             s["metrics"].get("engine_prompt_tokens", 0) + s["cap"] > s["metrics"]["engine_context_window"]]
    case = row["case"]
    reads = row["lookups"] if isinstance(row["lookups"], int) else len(row["lookups"])
    omitted = len(steps[0]["omitted"]) if "omitted" in steps[0] else None
    needed = (condition.startswith("placeholder") and case.startswith("A")) or (
        case in ("python", "search") and condition == "auto-on" and not steps[0]["visible"])
    rejection = [i for i, s in enumerate(steps) if s["status"] == "context_limit_exceeded"]
    if row["error"] == "context_limit_exceeded":
        rejection.append(len(steps) - 1)
    return dict(profile=profile, case=case, rows=size, mode=condition, result=result, ok=int(result == "correct"),
                omitted=omitted, need=int(needed), needed=int(needed and reads > 0),
                needless=int(not needed and reads > 0), reads=reads,
                found=int(row.get("found", row.get("lookup_found", False))),
                calls=len(row["calls"]), seconds=row["seconds"], rounds=len(steps), peak=peak,
                initial=metrics[0].get("engine_prompt_tokens"), input=inp, cached=cache, output=out,
                reasoning=total("reasoning"), cost=cost, cold=cold, first=int(0 in rejection),
                later=sum(i > 0 for i in rejection), above=len(above),
                length=sum(s.get("finish") == "length" for s in above), error=row["error"])


def read(path):
    with path.open() as stream:
        yield from map(json.loads, stream)


def compare(archive, output):
    keys = {r["case"] for r in read(archive / "glimmer.jsonl")}
    assert len(keys) == 26
    decisions = output / "review.json"
    review = json.loads(decisions.read_text()) if decisions.exists() else {}
    for profile, paths in (("high", ("high", "remaining/qwen38")), ("off", ("off",)), ("glimmer", ("glimmer",)),
                           ("gemma", ("gemma035/gemma", "gemma035/gemma180")),
                           ("gemmaOff", ("gemma035/gemmaOff", "gemma035/gemma290Off"))):
        gemma = profile.startswith("gemma")
        for path in paths:
            with (archive / f"{path}-scores.csv").open() as f:
                scores = {(r["case"], r["condition"]): r["result"] for r in csv.DictReader(f)}
            for r in read(archive / f"{path}.jsonl"):
                case, mode = r["case"], r["condition"]
                if r["result"] == "budget" or case not in keys or mode not in ("full-off", "placeholder-on"):
                    continue
                if gemma and (case[1] != "L" or mode != "full-off"):
                    continue
                size = 180 if path in ("gemma035/gemma180", "gemma035/gemmaOff") else 290
                old = score(profile, r, scores[case, mode], mode + "-old", size)
                if r["cost"] is not None:
                    assert abs(old["cost"] - r["cost"]) < 1e-10
                yield old
        log = output / f"{profile}.jsonl"
        if log.exists():
            for r in read(log):
                result = review.get(profile + "/" + r["id"], outcome(r))
                yield score(profile, r, result, r["condition"], r["rows"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("output", type=Path)
    rows = list(compare(**vars(parser.parse_args())))
    assert len({(r["profile"], r["case"], r["mode"], r["rows"]) for r in rows}) == len(rows)
    if len(rows) != 452:
        print(f"Partial run, {len(rows)} of 452 trials including 208 archived references", file=sys.stderr)
    writer = csv.DictWriter(sys.stdout, fieldnames=rows[0])
    writer.writeheader()
    writer.writerows(rows)
