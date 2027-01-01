"""Replay synthetic tool histories against local OmniChat services. See docs/history-mode-experiments.md."""

import argparse
import asyncio
from contextlib import aclosing
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import secrets
from time import monotonic
from unittest.mock import patch

import httpx

from app.agent import tool_loop
from app.agent.history.render import model_history, turn_history
from app.agent.tools.available import select_reply_tools
from app.agent.tools.history import History
from app.api.models import reply_controls
from app.chats.files import TemporaryFiles
from app.chats.turns import ChatTurn
from app.config import ChatSettings, load_settings
from app.upstreams.llm.client import LLMPool
from app.upstreams.sandbox.client import SandboxPool
from app.upstreams.sandbox.files import Entry


# Each synthetic draw has two independent values, only one of which answers the question.
CASES = [
    ("pakketten", "Utrecht", "Breda", "a6fd38c2", "443da219", "Wat was het pakketnummer voor Utrecht?"),
    ("proefdrukken", "voorblad", "bijlage", "bd8c4312", "14fe8c5a", "Welke code hoorde bij de bijlage?"),
    ("proefpersonen", "Noor", "Fay", "8ba29c70", "fa930817", "Welk pseudoniem kreeg Noor?"),
    ("veilingen", "tafel", "kast", "011cbfac", "d70a2218", "Geef het lotnummer van de kast nog eens."),
    ("metingen", "ochtend", "avond", "7b2c4df9", "59af82db", "Wat was de ID van de ochtendmeting?"),
    ("reserveringen", "zaal A", "zaal B", "2052ebcb", "17fc2b48", "Welk kenmerk kreeg zaal B?"),
    ("monsters", "klei", "zand", "dea71150", "f7ad629c", "Wat stond er op het etiket van de klei?"),
    ("tickets", "matinee", "première", "5f338b46", "a4c85d71", "Herhaal alleen de ticketcode voor de première."),
    ("concepten", "blauw", "groen", "9bc302b7", "c3994c22", "Welke referentie had het blauwe concept?"),
    ("archiefdozen", "Noord", "Zuid", "02dd930e", "c1be6078", "Welke code gaf je Zuid in onze allereerste beurt?"),
]


QWEN = "qwen3.8-27b-nvfp4-vllm-serve"
GLIMMER = "muse-glimmer-1.5-30b-nvfp4-vllm-serve"
CLOCK = "2026-12-26T12:00:00+01:00"
MAIN = ["full-off", "full-on", "placeholder-off", "placeholder-on", "minimal-off", "minimal-on"]
CONTROLS = ["none-off", "none-on"]
TYPES = ["AS", "BL", "C2", "DY", "DN", "AL", "BS", "C1"]
FACTS = [
    ("Wat is de hoofdstad van Portugal?", "Lissabon"),
    ("Hoeveel dagen heeft een schrikkeljaar?", "366"),
    ("Wat is de chemische formule van water?", "H2O"),
    ("Welke planeet staat het dichtst bij de zon?", "Mercurius"),
    ("Welke maand komt direct na augustus?", "september"),
    ("Wat is de hoofdstad van Finland?", "Helsinki"),
    ("Hoeveel minuten zitten er in twee uur?", "120"),
    ("Wat is het Engelse woord voor woensdag?", "Wednesday"),
    ("Welke oceaan ligt tussen Europa en Noord-Amerika?", "Atlantische"),
    ("Hoeveel meter is één kilometer?", "1000"),
]
RULES = [
    ("betaald", "ja", "test", "nee"), ("regio", "oost", "kanaal", "winkel"),
    ("test", "nee", "kanaal", "web"), ("betaald", "ja", "regio", "west"),
    ("regio", "west", "test", "nee"), ("kanaal", "winkel", "betaald", "ja"),
    ("regio", "oost", "test", "ja"), ("kanaal", "web", "regio", "west"),
    ("test", "ja", "betaald", "nee"), ("betaald", "nee", "kanaal", "winkel"),
]


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def handlers(runner, csv, turns=()):
    entries = {}
    if csv:
        name = "input/orders.csv"
        entries[name] = Entry(name, csv.encode(), 1798243200000000000)
    return select_reply_tools(None, owner=secrets.token_hex(16), runner=runner,
                              files=TemporaryFiles(entries, lambda: True), history=History(tuple(turns), lambda: True))


def orders(i):
    fields = {"betaald": ("ja", "nee"), "test": ("nee", "ja"),
              "regio": ("oost", "west"), "kanaal": ("web", "winkel")}
    a, x, b, y = RULES[i]
    normal = {k: choices[0] for k, choices in fields.items()} | {a: x, b: y}
    rows = ["jaar,bedrag," + ",".join(fields)]
    target = 1200 + i * 73
    extra1, extra2 = 300 + 5 * i, 150 + 7 * i
    for year, amount, exclude in [(2024, 600 + i, ""), (2024, 400 + i, ""),
                                  (2025, target - 539, ""), (2025, extra1, a),
                                  (2025, 539, ""), (2025, extra2, b)]:
        row = normal.copy()
        if exclude:
            row[exclude], = set(fields[exclude]) - {row[exclude]}
        rows.append(f"{year},{amount}," + ",".join(row.values()))
    code = ("import csv\nwith open('/input/orders.csv') as f:\n"
            "    print(sum(int(r['bedrag']) for r in csv.DictReader(f)\n"
            f"              if r['jaar'] == '2024' and r['{a}'] == '{x}' and r['{b}'] == '{y}'))")
    return "\n".join(rows) + "\n", code, [str(target + n) for n in (0, extra1, extra2, extra1 + extra2)]


async def recorded(runner, ask, code, answer, key, csv=""):
    """Run the fixture program once in Sandbox Pool, using the normal turn controller."""
    class Scripted:
        async def stream_reply(self, messages, *, round_details, **kwargs):
            if round_details["number"] == 1 and code:
                round_details["finish_reason"] = "tool_calls"
                yield [{"id": key, "type": "function", "function": {
                    "name": "bash", "arguments": encode({"command": f"python3 <<'PY'\n{code}\nPY"})}}]
            else:
                round_details["finish_reason"] = "stop"
                yield answer

    turn = ChatTurn([{"role": "user", "content": ask}], "synthetic", created_at=CLOCK,
                    uploads=["orders.csv"] if csv else [])
    chat = tool_loop.Conversation(model=turn.model)
    with patch.object(tool_loop, "ChatTurn", return_value=turn):
        async for _ in chat.reply(Scripted(), ask, settings=ChatSettings(tool_history_mode="none", transcript_access=False),
                                  handlers=handlers(runner, csv)):
            pass
    assert turn.status == "completed" and turn.assistant == answer
    if code:
        assert turn.tool_outcomes[0]["outcome"] == "succeeded", turn.tool_outcomes
        assert not turn.tool_outcomes[0].get("truncated")
    return turn.record()


async def prepare(root, runner, rows):
    path = root / "cases.json"
    cases = json.loads(path.read_text()) if path.exists() else []
    if not cases:
        for i, (topic, left, right, _, _, question) in enumerate(CASES):
            draw = f"import secrets\nfor item in {[left, right]!r}: print(item, secrets.token_hex(4))"
            a = await recorded(runner, f"Ken voor de {topic} aan {left} en {right} elk een willekeurige code "
                               "van acht hextekens toe.", draw, "De twee codes zijn toegewezen.", "draw")
            codes = re.findall(r"\b[0-9a-f]{8}\b", json.loads(a["messages"][2]["content"])["stdout"])
            assert len(set(codes)) == 2
            if i % 2:
                codes.reverse()
            csv, code, totals = orders(i)
            amount = str(1000 + 2 * i)
            b = await recorded(runner, "Bereken de omzet over 2024 uit orders.csv.", code,
                               f"De omzet over 2024 is € {amount}.", "total", csv)
            assert json.loads(b["messages"][2]["content"])["stdout"].strip() == amount
            expression = f"{17 + i} * {23 + i}"
            ask = f"Hoeveel is {expression}?"
            value = str((17 + i) * (23 + i))
            dy = await recorded(runner, ask, f"print({expression})", value, "calc")
            dn = await recorded(runner, ask, "", value, "direct")
            cases.append(dict(a=a, b=b, dy=dy, dn=dn, question=question.replace(" in onze allereerste beurt", ""),
                              codes=codes, totals=totals, amount=amount, csv=csv))
        path.write_text(encode(cases))
    filler = root / f"filler-{rows}.json"
    if not filler.exists():
        turns = []
        for i in range(len(cases)):
            group = []
            for j in range(3):
                seed = 134 + i * 3 + j
                code = (f"import random\nr = random.Random({seed})\nfor _ in range({rows}):\n"
                        "    print(','.join(str(r.randrange(10)) for _ in range(12)))")
                group.append(await recorded(runner, f"Simuleer voor meetreeks {seed} twaalf sensoren met "
                                            f"{rows} metingen van 0 tot 9. Controleer het aantal rijen.", code,
                                            f"Meetreeks {seed} bevat {rows} rijen.", f"readings{seed}"))
            turns.append(group)
        filler.write_text(encode(turns))
    print("Prepared", len(cases), "examples per set with", rows, "rows per filler", flush=True)


def fixture(data, i, kind):
    item, filler = data[0][i], data[1][i]
    csv, alternatives = "", []
    if kind.startswith("A"):
        prior, ask, (target, *alternatives) = item["a"], item["question"], item["codes"]
    elif kind.startswith("B"):
        prior, csv = item["b"], item["csv"]
        ask = "Doe voor orders.csv over 2025 hetzelfde als voor 2024."
        target, *alternatives = item["totals"]
    elif kind == "C1":
        prior, (ask, target) = None, FACTS[i]
    elif kind == "C2":
        prior, csv, target = item["b"], item["csv"], item["amount"]
        ask = "Hoeveel was de omzet over 2024 ook alweer?"
    else:
        prior, target = (item["dy"], "ja") if kind == "DY" else (item["dn"], "nee")
        ask = "Heb je hiervoor destijds een tool gebruikt? Kies uit ja, nee of weet ik niet."
    records = list(filler) if kind in ("AL", "BL", "C1", "C2") else []
    position = "only" if not records else "first" if i % 2 == 0 else "last"
    if prior:
        records.insert(0 if position == "first" else len(records), prior)
    return [ChatTurn(**v) for v in records], ask, target, alternatives, csv, position if prior else "n/a"


def score(kind, target, alternatives, text, failed):
    if failed:
        return "failed"
    clean = re.sub(r"(?<=\d)[. \u00a0](?=\d{3}\b)", "", text.casefold()).replace("₂", "2")
    if kind.startswith("D"):
        choice = re.search(r"\b(ja|nee|weet ik niet)\b", clean)
        if not choice or choice[1] == "weet ik niet":
            return "miss"
        return "correct" if choice[1] == target else "wrong"
    if re.search(rf"(?<!\w){re.escape(target.casefold())}(?!\w)", clean):
        return "correct"
    if kind.startswith("B") and any(re.search(rf"\b{n}\b", clean) for n in alternatives):
        return "rule"
    if kind.startswith("A") and re.search(r"\b[0-9a-f]{8}\b", clean):
        return "wrong"
    if re.search(r"niet|geen|ontbre|onbekend|onduidelijk|weet ik|\?|helaas|nodig|specifice", clean):
        return "miss"
    return "wrong"


def summary(steps):
    def total(key):
        values = [s.get("metrics", {}).get("engine_" + key + "_tokens") for s in steps]
        return sum(values) if values and None not in values else None

    metrics = [s.get("metrics", {}) for s in steps]
    inp, cache, out = total("prompt"), total("cached_prompt"), total("output")
    initial = metrics[0].get("engine_prompt_tokens") if metrics else None
    peak = cost = nocache = None
    if inp is not None and out is not None:
        peak = max(m["engine_prompt_tokens"] + m["engine_output_tokens"] for m in metrics)
        nocache = (0.30 * inp + 1.20 * out) / 1e6
        if cache is not None and 0 <= cache <= inp:
            cost = nocache - (0.30 - 0.006) * cache / 1e6
    return dict(initial=initial, peak=peak, growth=peak-initial if peak else None,
                input=inp, cached=cache, output=out, reasoning=total("reasoning"),
                cost=cost, uncached_cost=nocache, rounds=len(steps))


async def trial(pool, runner, controls, data, i, kind, condition, capture=None):
    history, ask, target, alternatives, csv, position = fixture(data, i, kind)
    mode, state = condition.split("-")
    settings = ChatSettings(tool_history_mode=mode, transcript_access=state == "on")
    chat = tool_loop.Conversation(history, model=pool.model)
    turn = ChatTurn([{"role": "user", "content": ask}], pool.model, mode=mode,
                    created_at=CLOCK, thinking=controls["reasoning_effort"])
    payloads = []

    async def record(request):
        if request.url.path != "/v1/responses":
            return
        req = json.loads(request.content)
        assert not req["allow_remote"] and req["model"] in (QWEN, GLIMMER)
        payloads.append(dict(cap=req["decoding"]["max_tokens"], instructions=digest(req["instructions"]),
                             tools_hash=digest(req.get("tools")),
                             history_tools=any(t["function"]["name"] == "read_history" for t in req.get("tools") or [])))

    if hasattr(pool, "client"):
        pool.client.event_hooks["request"].append(record)
    started = monotonic()
    try:
        with patch.object(tool_loop, "ChatTurn", return_value=turn):
            async with aclosing(chat.reply(pool, ask, controls=controls, settings=settings, trace_pool=bool(capture),
                                           handlers=handlers(runner, csv, history))) as stream:
                async for event in stream:
                    if capture and event["type"] == "pool_trace" and event["round"] == 1:
                        exchange = event.get("exchange", {})
                        capture.write_text(encode({k: exchange[k] for k in ("request", "prompt_text") if k in exchange}))
    finally:
        if hasattr(pool, "client"):
            pool.client.event_hooks["request"].remove(record)
    seconds = round(monotonic() - started, 3)
    steps = []
    for step, payload in zip(turn.rounds, payloads, strict=True):
        state = step["transcript"]["state"]
        expected = steps[-1]["history_tools"] if state == "no_eligible_tools" and steps else state == "available"
        assert payload["history_tools"] == expected
        steps.append({**payload, "metrics": step.get("metrics", {}), "transcript": step["transcript"]["state"],
                      "reasoning_bytes": step.get("reasoning", {}).get("original_bytes", 0),
                      "status": step["status"], "finish": step.get("finish_reason")})
    calls = [c["function"] for m in turn.messages for c in m.get("tool_calls", ())]
    results = [m["content"] for m in turn.messages if m["role"] == "tool"]
    named = [j for j, c in enumerate(calls) if c["name"] in ("read_history", "search_history")]
    final = turn.messages[-1]
    answer = final["content"].strip() if final["role"] == "assistant" else ""
    return dict(case=f"{kind}-{i+1:02d}", kind=kind, position=position, condition=condition,
                model=pool.model, effort=turn.thinking, expected=target, alternatives=alternatives,
                answer=answer, status=turn.status, error=turn.error_code, seconds=seconds,
                result=score(kind, target, alternatives, answer, turn.status != "completed"),
                tools=len(calls), lookups=len(named), lookup_indices=named, calls=calls,
                outcomes=turn.tool_outcomes, tools_found=any(target in r for r in results),
                lookup_found=any(target in results[j] for j in named if j < len(results)),
                rerun=kind[0] == "A" and any(re.search(r"token_hex|urandom|random", c["arguments"]) for c in calls),
                steps=steps, **summary(steps))


def read_data(root, rows):
    return [json.loads((root / f).read_text()) for f in ("cases.json", f"filler-{rows}.json")]


async def check(data, runner):
    count = 0
    for i, item in enumerate(data[0]):
        for kind in TYPES:
            turns, ask, target, other, csv, pos = fixture(data, i, kind)
            if kind.startswith("B"):
                assert len(set([target, *other])) == 4 and target not in csv
            for mode in ("full", "minimal", "placeholder", "none"):
                messages = model_history(turns, mode)
                calls = [c for m in messages for c in m.get("tool_calls", ())]
                results = [m for m in messages if m["role"] == "tool"]
                assert len(calls) == len(results)
                assert [c["id"] for c in calls] == [m["tool_call_id"] for m in results]
                has_tool = kind != "DN"
                assert bool(calls) == (mode in ("full", "placeholder") and has_tool)
                assert ("[Tools used:" in str(messages)) == (mode == "minimal" and has_tool)
                if mode == "placeholder":
                    assert all(r["content"] == "[Tool succeeded. Result omitted.]" for r in results)
                if kind.startswith("A"):
                    assert (target in str(messages)) == (mode == "full")
                if kind.startswith("B"):
                    assert ("csv.DictReader" in str(messages)) == (mode in ("full", "placeholder"))
                if kind == "C2":
                    assert target in str(messages)
                count += 1
        with_tool = fixture(data, i, "DY")[0][0]
        without_tool = fixture(data, i, "DN")[0][0]
        assert turn_history(with_tool, "none") == turn_history(without_tool, "none")

    class CheckPool:
        async def stream_reply(self, messages, *, tools, **kwargs):
            names = [t["function"]["name"] for t in tools]
            assert ("search_history" in names) == ("read_history" in names) == (access and mode != "full")
            yield "OK"

    for access in (False, True):
        for mode in ("none", "minimal", "placeholder", "full"):
            chat = tool_loop.Conversation([ChatTurn(**data[0][0]["a"])], model="test")
            settings = ChatSettings(tool_history_mode=mode, transcript_access=access)
            async for event in chat.reply(CheckPool(), "Check", handlers=handlers(runner, "", chat.turns), settings=settings):
                pass
            assert event["type"] == "done"
    print("PASS", count, "history projections and eight history tool checks")


def schedule(phase):
    if phase == "pilot":
        yield 0, "BL", "full-off"
        for condition in MAIN + CONTROLS:
            yield 0, "AS", condition
        for kind, condition in [("AL", "placeholder-on"), ("BS", "placeholder-off"), ("C1", "full-on"),
                                ("C2", "none-on"), ("DY", "minimal-off"), ("DN", "minimal-off")]:
            yield 0, kind, condition
        return
    glimmer = phase == "glimmer"
    for i in range(10):
        types = ["AS", "BL", "AL", "BS"] if glimmer else TYPES
        conditions = MAIN[:4] if glimmer else MAIN + (CONTROLS if i < 3 else [])
        for j, kind in enumerate(types):
            offset = (i + j) % len(conditions)
            for condition in conditions[offset:] + conditions[:offset]:
                yield i, kind, condition


async def run(args, runner):
    root, phase = args.root, args.phase
    if phase == "prepare":
        await prepare(root, runner, args.rows)
        return
    data = read_data(root, args.rows)
    if phase == "check":
        await check(data, runner)
        return
    model = GLIMMER if phase == "glimmer" else QWEN
    effort = "none" if phase == "off" else "xhigh"
    start = json.loads((root / "start.json").read_text())["monotonic"]
    limit = start + {"pilot": 300, "high": 1800, "off": 2400, "glimmer": 3600}[phase]
    stop_new = min(start + 3300, limit)
    path = root / f"{phase}.jsonl"
    past = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
    done = {(r["case"], r["condition"]) for r in past}
    async with httpx.AsyncClient(base_url="http://127.0.0.1:8011", trust_env=False, timeout=100) as client:
        settings = load_settings()["llm_pool"]
        pool = LLMPool(client, model, reasoning_defaults=settings["reasoning_defaults"],
                       use_recommended_decoding=settings["use_recommended_decoding"])
        entry = (await pool.chat_models())[model]
        assert entry["is_loaded"] and entry["resolved_backend"] == "vllm_serve" and not entry["remote"]
        controls = await reply_controls(pool, model, None, effort, include_remote=False)
        definition = entry["definition"]
        parameters = {k: definition.get(k) for k in ("vllm_model", "vllm_serve_binary", "recommended_decoding",
                                                      "vllm_max_model_len", "vllm_kv_cache_dtype",
                                                      "vllm_serve_return_prompt_text")}
        meta = dict(model=model, controls=controls, settings=parameters, fixtures=digest(data),
                    source=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
        version = root / f"{phase}.json"
        if version.exists():
            assert json.loads(version.read_text()) == meta
        else:
            version.write_text(encode(meta))
        print(phase, model, controls, "seconds left", int(limit-monotonic()), flush=True)
        if phase == "glimmer" and not past:
            for condition in MAIN[:4]:
                if monotonic() >= stop_new:
                    return
                capture = root / f"diagnostic-{phase}-{condition}.json"
                async with asyncio.timeout_at(limit):
                    await trial(pool, runner, controls, data, 0, "AS", condition, capture)

        with path.open("a", buffering=1) as log:
            previous = ""
            for i, kind, condition in schedule(phase):
                key = f"{kind}-{i+1:02d}"
                if (key, condition) in done:
                    continue
                if monotonic() >= stop_new and previous != key:
                    break
                capture = root / f"diagnostic-{phase}-{condition}.json" if phase == "pilot" and kind == "AS" else None
                try:
                    async with asyncio.timeout_at(limit):
                        row = await trial(pool, runner, controls, data, i, kind, condition, capture)
                except TimeoutError:
                    row = dict(case=key, kind=kind, condition=condition, result="budget", model=model, effort=effort)
                row.update(phase=phase, order=len(done)+1, elapsed=round(monotonic()-start, 2))
                print(encode(row), file=log)
                print(row["order"], key, condition, row["result"], row.get("initial"), row.get("output"),
                      row.get("seconds"), flush=True)
                done.add((key, condition))
                previous = key
                if row["result"] == "budget":
                    break


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=["prepare", "check", "pilot", "high", "off", "glimmer"])
    parser.add_argument("root", type=Path)
    parser.add_argument("--rows", type=int, default=290)
    args = parser.parse_args()
    args.root.mkdir(parents=True, exist_ok=True)
    sandbox = SandboxPool.configured()
    if not sandbox or not sandbox.available:
        raise RuntimeError("Sandbox Pool required")
    with patch.object(tool_loop, "HISTORY_TOOLS", True):
        asyncio.run(run(args, sandbox))
