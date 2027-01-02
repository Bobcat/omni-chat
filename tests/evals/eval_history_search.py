"""Replay the two synthetic reading-room chats without models or a database.

Run with PYTHONPATH=. python tests/evals/eval_history_search.py.
The first 148 turns of 8784561f's history_summary/nl.jsonl supply the
messages and statuses. Cases 13–17 use four replacement turns. Keep repeat
searches so each of the 111 valid calls counts once.
"""

from collections import Counter
import json
from pathlib import Path
import re
from unittest.mock import patch

from app.agent.history.tokens import prose_tokens, result_budget
from app.agent.tools import history
from app.chats.turns import ChatTurn


def load(name):
    path = Path(__file__).with_name("history_search") / f"{name}.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def evidence(case, rows, quotation):
    text = " ".join(row["text"].casefold() for row in rows)
    if case == 1:
        return all(re.search(rf"\b{word}\b", text) for word in ("houtsnede", "lithografie", "ets", "gravure"))
    if case == 2:
        return any(row["position"] == 45 and "watermerk" in row["text"].casefold() for row in rows)
    required = {
        4: (quotation,), 8: ("dye-inkt",), 13: ("koperveer",), 14: ("zilverklank",),
        15: ("sa-3175", "sb-8492"), 16: ("max=386",), 17: ("min=137", "max=386"),
    }
    if case in required:
        return all(term in text for term in required[case])


def pages(turns, args):
    legacy = (16 * 1024, lambda s: len(s.encode()))
    ranked = list(history._matches(turns, **args))
    with patch.object(history, "_ranked", lambda turns, positions, scope, terms: positions):
        chronological = list(history._matches(turns, **args))
        first = history._lookup(turns, args, *legacy)
    assert sorted(ranked, key=lambda row: row["position"]) == chronological
    yield first
    yield history._lookup(turns, args, *legacy)
    for window in (32768, 65536, 262144):
        limit = result_budget(window)
        page = history._lookup(turns, args, limit, prose_tokens)
        assert prose_tokens(json.dumps(page["matches"], ensure_ascii=False)) <= limit
        yield page


def main():
    original = [ChatTurn(model="test", **row) for row in load("reading_room")]
    quotation = original[45].assistant.partition(".")[0].casefold() + "."
    changed = original.copy()
    for position, row in load("replacements"):
        changed[position] = ChatTurn(model="test", **row)
    late = changed.copy()
    late.append(late.pop(23))
    cases = load("queries")
    assert len(original) == 148 and len(cases) == 111
    names = ("chronological", "ranked 16 KiB", "ranked 2048", "ranked 4096", "ranked 8192")
    scores = [Counter() for _ in names]
    for case, args in cases:
        results = list(pages(changed if case >= 13 else original, args))
        if evidence(case, results[0]["matches"], quotation):
            assert all(evidence(case, page["matches"], quotation) for page in results[1:]), (case, args)
        for score, page in zip(scores, results):
            rows = page["matches"]
            score["matches"] += page["total_matches"]
            score["bytes"] += len(json.dumps(rows, ensure_ascii=False).encode()) if rows else 0
            score["cut"] += page["truncated"]
            found = evidence(case, rows, quotation)
            if found is not None:
                score["checks"] += 1
                score["top5"] += evidence(case, rows[:5], quotation)
                score["page"] += found
        if case in (13, 14):
            for score, page in zip(scores, pages(late, args)):
                score["late"] += evidence(case, page["matches"], quotation)
                score["bells"] += 1

    print("order           first 5   page 1   late bell   matches   bytes   truncated")
    for name, score in zip(names, scores):
        print(f"{name:15} {score['top5']}/84     {score['page']}/84    {score['late']}/20"
              f"       {score['matches']}      {score['bytes']}  {score['cut']}/111")
        assert (score["checks"], score["bells"], score["matches"], score["page"]) == (84, 20, 2250, 60)
    assert (scores[0]["top5"], scores[0]["late"], scores[0]["bytes"]) == (28, 14, 461563)
    assert (scores[1]["top5"], scores[1]["late"], scores[1]["bytes"]) == (59, 20, 460999)
    assert all((s["top5"], s["late"]) == (59, 20) for s in scores[2:])
    assert [s["cut"] for s in scores[2:]] == [25, 8, 0]


if __name__ == "__main__":
    main()
