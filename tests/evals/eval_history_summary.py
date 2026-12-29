"""Compare local history selection or run the two-step writer on frozen synthetic chats."""

import argparse
import json
from pathlib import Path
import re
from time import monotonic

import httpx

from app import prompts
from app.conversation.model import ChatTurn
from .bench_compaction import compact, digest

ROOT = Path(__file__).with_name("history_summary")
MODEL = "gemma-4-26b-a4b-it-nvidia-nvfp4-vllm-serve"


def obj(**fields):
    return dict(type="object", properties=fields, required=list(fields), additionalProperties=False)


def request(phase, rows):
    positions = dict(type="array", items=dict(type="integer"))
    if phase == "select":
        instructions = prompts.HISTORY_SELECTION_INSTRUCTIONS
        body = compact(rows) + "\n\n" + prompts.HISTORY_SELECTION_TASK
        schema = obj(positions=positions)
    else:
        instructions = prompts.HISTORY_SUMMARY_INSTRUCTIONS
        body = "\n".join(map(compact, rows)) + "\n\n" + prompts.HISTORY_SUMMARY_TASK
        paragraph = obj(turns=positions, text=dict(type="string"))
        schema = obj(paragraphs=dict(type="array", items=paragraph))
    return dict(model=MODEL, stream=False, thinking="disabled", allow_remote=False,
                instructions=instructions, decoding=dict(temperature=0.1, max_tokens=900),
                response_format=dict(type="json_schema", json_schema=dict(name="summary", strict=True, schema=schema)),
                input=body)


REQUEST_HASH = digest([request(phase, []) for phase in ("select", "write")])


def source(turn, position):
    data = dict(position=position, user=turn.user)
    if turn.uploads:
        data["uploads"] = turn.uploads
    if turn.tool_outcomes:
        data["tools"] = [f"{t['name']} ({t['outcome']})" for t in turn.tool_outcomes]
    if turn.status == "interrupted":
        data["interrupted"] = True
    if turn.answer_notice():
        data["truncated"] = True
    last = turn.rounds[-1] if turn.rounds else {}
    if not last.get("tools") and (index := last.get("assistant_message")) is not None:
        data["answer"] = turn.messages[index]["content"]
    return data


def exchanges(history, start, stop):
    return [source(history[i], i) for i in range(start, stop) if history[i].status != "failed"]


def selected(rows, value):
    ids = value["positions"]
    if not isinstance(ids, list) or not all(type(i) is int for i in ids):
        raise ValueError("Invalid positions")
    wanted = set(ids)
    kept = [row for row in rows if row["position"] in wanted]
    if len(kept) != len(ids):
        raise ValueError("Duplicate or unknown positions")
    return kept


def validate(phase, result, rows):
    if (result.get("reasoning_text") or result["metrics"].get("engine_reasoning_tokens")
            or result["metrics"]["engine_finish_reason"] != "stop"):
        raise ValueError("Unexpected reasoning or incomplete output")
    value = json.loads(result["output_text"])
    if phase == "select":
        return selected(rows, value), None
    if not isinstance(value, dict) or list(value) != ["paragraphs"] or not isinstance(value["paragraphs"], list):
        raise ValueError("Invalid summary")
    allowed = {e["position"] for e in rows}
    plain, linked = prompts.HISTORY_SUMMARY_START, prompts.HISTORY_SUMMARY_START + prompts.HISTORY_SOURCE_KEY
    labels = True
    for p in value["paragraphs"]:
        if (not isinstance(p, dict) or set(p) != {"turns", "text"}
                or not isinstance(p["turns"], list) or not isinstance(p["text"], str)):
            raise ValueError("Invalid paragraph")
        text = p["text"].strip()
        if not text or re.search(r"\[T?\d|\bturns\[\d|\(T?\d+(?:, *T?\d+)*\)", text):
            raise ValueError("Blank paragraph or inline label")
        text = " ".join(text.splitlines()).replace("[", "\\[").replace("]", "\\]")
        refs = p["turns"]
        p["turns"] = list(dict.fromkeys(i for i in refs if type(i) is int and i in allowed))
        labels &= bool(refs) and len(p["turns"]) == len(refs)
        plain += text + "\n"
        linked += text + " [" + ", ".join(f"T{i}" for i in p["turns"]) + "]\n"
    if max(len(compact(value).encode()), len((plain + prompts.HISTORY_SUMMARY_END).encode())) > 6144:
        raise ValueError("Summary too large")
    return value, labels and len((linked + prompts.HISTORY_SUMMARY_END).encode()) <= 6144


def histories(selection_only):
    for name, case in json.loads((ROOT / "cases.json").read_text()).items():
        history = [ChatTurn(**json.loads(line)) for line in (ROOT / f"{name}.jsonl").read_text().splitlines()]
        if digest([t.record() for t in history]) != case["hash"] or REQUEST_HASH != case["request_hash"]:
            raise ValueError("Frozen experiment changed")
        yield name, case["cuts"], exchanges(history, 0, case["cuts"][-1])
    if selection_only:
        for name, case in json.loads((ROOT / "selection.json").read_text()).items():
            rows = [r.copy() for r in case["exchanges"]]
            details = [r.pop("detail", "") for r in rows]
            yield name + "-short", case["cuts"], rows
            long = [dict(r, answer=d + "\n\n" + r["answer"]) if d else r for r, d in zip(rows, details)]
            yield name + "-long", case["cuts"], long


def run(client, log, name, cuts, history, chain, selection_only):
    def call(phase, start, rows):
        payload = request(phase, rows)
        row = dict(chat=name, chain=chain, start=start, stop=stop, phase=phase, request=digest(payload))
        then = monotonic()
        try:
            r = client.post("/v1/responses", json=payload)
            row["ms"] = round(1000 * (monotonic() - then))
            result = r.raise_for_status().json()
            row.update(metrics=result["metrics"], output=result["output_text"])
            if result["model"] != MODEL:
                raise RuntimeError("Unexpected writer")
            value, row["labels"] = validate(phase, result, rows)
        except (ValueError, httpx.HTTPError, KeyError, TypeError) as exc:
            value = None
            row["error"] = str(exc)
        print(compact(row), file=log, flush=True)
        print(name, chain, start, stop, phase, row.get("ms"), row.get("error", row.get("output")), flush=True)
        return value

    evidence = []
    for start, stop in zip([0] + cuts, cuts):
        batch = [r for r in history if start <= r["position"] < stop]
        chosen = call("select", start, batch)
        if selection_only:
            if start:
                call("select", start - 1, [r for r in history if start - 1 <= r["position"] < stop])
            continue
        if chosen is None:
            break
        evidence.extend(chosen)
        if evidence:
            call("write", start, evidence)
        if input("Safe to continue? [y/N] ") != "y":
            raise SystemExit("Paused for review")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--selection-only", action="store_true", help="compare zero and one turn of overlap")
    args = parser.parse_args()
    with httpx.Client(base_url="http://127.0.0.1:8011", trust_env=False, timeout=90) as client:
        models = client.get("/v1/admin/models").raise_for_status().json()["models"]
        entry = next(m for m in models if m["name"] == MODEL)
        caps = entry["capabilities"]
        if not (entry["is_loaded"] and entry["resolved_backend"] == "vllm_serve"
                and "json_schema" in caps["response_formats"] and "disabled" in caps["thinking_modes"]
                and entry["definition"]["vllm_max_model_len"] == 32768):
            raise SystemExit("Load the expected local 32k Gemma profile first")
        with args.output.open("x") as log:
            for chain in range(1, 4):
                for name, cuts, history in histories(args.selection_only):
                    run(client, log, name, cuts, history, chain, args.selection_only)
