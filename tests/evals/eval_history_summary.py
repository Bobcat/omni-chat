"""Run the frozen writer trial locally, pausing for a safety check after each result."""

import json
from pathlib import Path
import re
import sys
from time import monotonic

import httpx

from app import prompts
from app.conversation.compaction import HistoryIndex, message_tokens
from app.conversation.model import ChatTurn
from .bench_compaction import compact, digest

ROOT = Path(__file__).with_name("history_summary")
MODEL = "gemma-4-26b-a4b-it-nvidia-nvfp4-vllm-serve"


def obj(**fields):
    return dict(type="object", properties=fields, required=list(fields), additionalProperties=False)


PARAGRAPH = obj(turns=dict(type="array", items=dict(type="integer")), text=dict(type="string"))
REQUEST = dict(
    model=MODEL, stream=False, thinking="disabled", allow_remote=False,
    instructions=prompts.HISTORY_SUMMARY_INSTRUCTIONS,
    decoding=dict(temperature=0.1, max_tokens=900),
    response_format=dict(type="json_schema", json_schema=dict(
        name="summary", strict=True, schema=obj(paragraphs=dict(type="array", items=PARAGRAPH)))),
)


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


def writer_input(history, stop, start=0, previous=None):
    exchanges = [source(history[i], i) for i in range(start, stop) if history[i].status != "failed"]
    return dict(previous=previous, exchanges=exchanges)


def validate(result, data):
    if (result.get("reasoning_text") or result["metrics"].get("engine_reasoning_tokens")
            or result["metrics"]["engine_finish_reason"] != "stop"):
        raise ValueError("Unexpected reasoning or incomplete output")
    value = json.loads(result["output_text"])
    if not isinstance(value, dict) or list(value) != ["paragraphs"] or not isinstance(value["paragraphs"], list):
        raise ValueError("Invalid summary")
    allowed = {e["position"] for e in data["exchanges"]}
    for p in (data["previous"] or {}).get("paragraphs", []):
        allowed.update(p["turns"])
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


def run(client, log, name, case):
    history = [ChatTurn(**json.loads(line)) for line in (ROOT / f"{name}.jsonl").read_text().splitlines()]
    if digest([t.record() for t in history]) != case["hash"] or digest(REQUEST) != case["request_hash"]:
        raise ValueError("Frozen experiment changed")

    def update(tag, stop, start=0, previous=None):
        data = writer_input(history, stop, start, previous)
        index = HistoryIndex(history, stop, True)
        row = dict(chat=name, trial=tag, start=start, stop=stop, input_hash=digest(data),
                   removed=sum(message_tokens(t.history("full")) for t in history[start:stop]),
                   index_lines=len(index.lines))
        then = monotonic()
        try:
            r = client.post("/v1/responses", json=dict(REQUEST, input=compact(data)))
            row["ms"] = round(1000 * (monotonic() - then))
            result = r.raise_for_status().json()
            row.update(metrics=result["metrics"], output=result["output_text"])
            if result["model"] != MODEL:
                raise RuntimeError("Unexpected writer")
            value, row["labels"] = validate(result, data)
        except (ValueError, httpx.HTTPError, KeyError, TypeError) as exc:
            value = None
            row["error"] = str(exc)
        print(compact(row), file=log, flush=True)
        print(name, tag, start, stop, row.get("ms"), row.get("error", row.get("output")), flush=True)
        if input("Safe to continue? [y/N] ") != "y":
            raise SystemExit("Paused for review")
        return value

    cuts = case["cuts"]
    for chain in range(1, 4):
        start, previous = 0, None
        for n, stop in enumerate(cuts, 1):
            value = update(f"{chain}.{n}", stop, start, previous)
            if value is not None:
                start, previous = stop, value
            if name == "nl" and chain == 1 and n == 2:
                second = value
    update("direct", case["direct"])
    if name == "nl" and second is not None:
        update("recovery", cuts[3], cuts[1], second)


if __name__ == "__main__":
    with httpx.Client(base_url="http://127.0.0.1:8011", trust_env=False, timeout=90) as client:
        models = client.get("/v1/admin/models").raise_for_status().json()["models"]
        entry = next(m for m in models if m["name"] == MODEL)
        caps = entry["capabilities"]
        if not (entry["is_loaded"] and entry["resolved_backend"] == "vllm_serve"
                and "json_schema" in caps["response_formats"] and "disabled" in caps["thinking_modes"]
                and entry["definition"]["vllm_max_model_len"] == 32768):
            raise SystemExit("Load the expected local 32k Gemma profile first")
        with Path(sys.argv[1]).open("x") as log:
            for name, case in json.loads((ROOT / "cases.json").read_text()).items():
                run(client, log, name, case)
