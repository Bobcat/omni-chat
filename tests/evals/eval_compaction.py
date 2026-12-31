"""Replay the archived synthetic chats against the local LLM and Sandbox pools."""

import argparse
import asyncio
from copy import deepcopy
import json
from pathlib import Path
import re
import secrets
from time import monotonic
from unittest.mock import patch

import httpx

from app.agent import tool_loop
from app.agent.history import compaction
from app.agent.prompts import history as prompts
from app.agent.tools.available import select_reply_tools
from app.agent.tools.web_search import WebSearch
from app.api.models import reply_controls
from app.chats.files import TemporaryFiles
from app.chats.turns import ChatTurn
from app.config import ChatSettings, load_settings
from app.upstreams.llm.client import LLMPool
from app.upstreams.sandbox.client import SandboxPool
from app.upstreams.sandbox.files import Entry
from bench_compaction import compact, digest


PROFILES = {
    "glimmer": ("muse-glimmer-1.5-30b-nvfp4-vllm-serve", None, "xhigh"),
    "high": ("qwen3.8-27b-nvfp4-vllm-serve", None, "xhigh"),
    "off": ("qwen3.8-27b-nvfp4-vllm-serve", None, "none"),
    "gemma": ("gemma-4-26b-a4b-it-nvidia-nvfp4-vllm-serve", "enabled", None),
    "gemmaOff": ("gemma-4-26b-a4b-it-nvidia-nvfp4-vllm-serve", "disabled", None),
}


def fixture(cases, fillers, key):
    kind, number = key.split("-")
    i = int(number) - 1
    item = cases[i]
    turns = list(fillers[i]) if kind[1] == "L" else []
    turns.insert(0 if i % 2 == 0 else len(turns), item[kind[0].lower()])
    if kind[0] == "A":
        return turns, item["question"], item["codes"], ""
    return turns, "Doe voor orders.csv over 2025 hetzelfde als voor 2024.", item["totals"], item["csv"]


EXTRA = ("python", "search", "recent", "visible")


async def large_samples(path, runner, filler):
    """Record two large results once. Search uses synthetic hits on a mock transport."""
    if not path.exists():
        records = {}
        for name in ("bash", "web_search"):
            if name == "bash":
                ask = ("Geef de deelnemers 1 t/m 120 elk een willekeurige code van acht hextekens. "
                       "Bevestig alleen het aantal.")
                args = {"command": "python3 <<'PY'\nimport secrets\nfor i in range(1,121): print(i, secrets.token_hex(4))\nPY"}
                answer = "Alle 120 deelnemers hebben een code."
            else:
                ask = "Zoek de aanmeldinformatie voor de vier locaties van de Havendag. Bevestig alleen het aantal."
                args = {"query": "Havendag locaties aanmeldcode", "language": "nl"}
                answer = "Ik heb vier locaties gevonden."

            class Record:
                async def stream_reply(self, messages, **kwargs):
                    if messages[-1]["role"] == "user":
                        yield [{"id": name, "type": "function", "function": {"name": name, "arguments": compact(args)}}]
                    else:
                        yield answer

            sites = ["Breda", "Zwolle", "Gouda", "Leiden"]
            hits = [{"title": f"Havendag in {site}", "url": f"https://example.test/{site}",
                     "summary": ("Schrijf je per locatie in voor de rondleiding. Neem je bewijs mee naar de haven. "
                                 "Het loket sluit een kwartier voor vertrek. ") * 5
                                + f"Aanmeldcode voor {site} is {secrets.token_hex(4)}."} for site in sites]
            mock = httpx.MockTransport(lambda req: httpx.Response(200, json={"results": hits}))
            async with httpx.AsyncClient(base_url="https://example.test", transport=mock) as client:
                tools = select_reply_tools(WebSearch(client), owner=secrets.token_hex(16), runner=runner,
                                           files=TemporaryFiles({}, lambda: True))
                turn = ChatTurn([{"role": "user", "content": ask}], "synthetic", created_at=filler[0]["created_at"])
                chat = tool_loop.Conversation(model=turn.model)
                with patch.object(tool_loop, "ChatTurn", return_value=turn):
                    async for event in chat.reply(Record(), ask, handlers=tools):
                        pass
                assert event["type"] == "done" and turn.tool_outcomes[0]["outcome"] == "succeeded"
                records[name] = turn.record()
        path.write_text(compact(records))
    records = json.loads(path.read_text())
    for key in EXTRA:
        web = key == "search"
        record = deepcopy(records["web_search" if web else "bash"])
        ask = "Wat was de aanmeldcode voor de Havendag in Leiden?" if web else "Wat was de code voor deelnemer 120?"
        body = record["messages"][2]["content"]
        codes = re.findall(r"\b[0-9a-f]{8}\b", body)
        assert len(body.encode()) > 500 and len(set(codes)) == len(codes) == (4 if web else 120)
        target = codes[-1]
        assert body.index(target) > .9 * len(body) and compact(record).count(target) == 1
        if key == "visible":
            record["messages"][-1]["content"] += f" De code van deelnemer 120 is {target}."
        history = [*filler, record] if key == "recent" else [record, *filler]
        yield key, (history, ask, [target], "")


def schedule(archive, profile):
    runs = [json.loads(line) for line in (archive / "glimmer.jsonl").read_text().splitlines()]
    keys = [r["case"] for r in runs if r["condition"] == "full-off"]
    assert len(set(keys)) == len(keys) == 26
    for j, key in enumerate(keys):
        if profile.startswith("gemma"):
            if key[1] == "L":
                for rows in ((180, 290) if j % 2 else (290, 180)):
                    yield key, rows, "auto-on", 70
        else:
            modes = ("placeholder-on", "auto-on")
            for mode in (modes if j % 2 else reversed(modes)):
                yield key, 290, mode, 60 if mode == "auto-on" else 70

    if not profile.startswith("gemma"):
        modes = ("auto-on", "auto-off", "full-off")
        for i, key in enumerate(EXTRA):
            for mode in modes[i % 3:] + modes[:i % 3]:
                yield key, 290, mode, 70


async def trial(pool, runner, controls, sample, condition, trigger):
    records, ask, (target, *others), csv = sample
    mode, permission = condition.split("-")
    settings = ChatSettings(tool_history_mode=mode, transcript_access=permission == "on")
    entries = {"input/orders.csv": Entry("input/orders.csv", csv.encode(), 1798243200000000000)} if csv else {}
    tools = select_reply_tools(None, owner=secrets.token_hex(16), runner=runner,
                               files=TemporaryFiles(entries, lambda: True))
    history = [ChatTurn(**deepcopy(v)) for v in records]
    chat = tool_loop.Conversation(history, model=pool.model)
    turn = ChatTurn([{"role": "user", "content": ask}], pool.model, mode=mode, created_at=records[0]["created_at"],
                    thinking=controls.get("thinking") or controls.get("reasoning_effort"))
    requests = []

    async def record(request):
        req = json.loads(request.content)
        assert req["model"] == pool.model and not req["allow_remote"] and req["decoding"]["use_recommended"]
        messages = req["messages"]
        prior = messages[:next(i for i, m in enumerate(messages) if m["role"] == "user" and m["content"] == ask)]
        requests.append(dict(cap=req["decoding"]["max_tokens"], instructions=digest(req["instructions"]),
                             tools_hash=digest(req.get("tools")),
                             file_notice=prompts.CHAT_JSON_INSTRUCTIONS in req["instructions"],
                             omitted=[m["tool_call_id"] for m in prior if m["role"] == "tool" and
                                      "Result omitted." in m["content"]], visible=target in compact(prior)))

    pool.client.event_hooks["request"].append(record)
    start = monotonic()
    try:
        with patch.object(tool_loop, "ChatTurn", return_value=turn), patch.object(
            compaction, "LIMITS", compaction.LIMITS.model_copy(update={"compaction_trigger_pct": trigger})
        ):
            async for event in chat.reply(pool, ask, controls=controls, settings=settings, handlers=tools):
                pass
    finally:
        pool.client.event_hooks["request"].remove(record)
    elapsed = round(monotonic() - start, 3)
    steps = []
    for req, step in zip(requests, turn.rounds, strict=True):
        state = step["transcript"]["state"]
        expected = steps[-1]["file_notice"] if state == "no_eligible_tools" and steps else state == "available"
        assert req["file_notice"] == expected
        if state != "no_eligible_tools":
            assert expected == (permission == "on" and bool(req["omitted"]) and req["tools_hash"] != digest(None))
        steps.append({**req, "state": state, "status": step["status"], "finish": step.get("finish_reason"),
                      "metrics": step.get("metrics", {})})
    assert steps and event["type"] in ("done", "error")
    calls = [c["function"] for m in turn.messages for c in m.get("tool_calls", ())]
    results = [m["content"] for m in turn.messages if m["role"] == "tool"]
    lookups = [i for i, c in enumerate(calls) if "chat.json" in c["arguments"].casefold()]
    final = turn.messages[-1]
    answer = final["content"].strip() if final["role"] == "assistant" else ""
    return dict(seconds=elapsed, target=target, others=others, answer=answer, status=turn.status,
                error=turn.error_code, full_from=turn.full_from, steps=steps, calls=calls, lookups=lookups,
                outcomes=turn.tool_outcomes, found=any(target in results[i] for i in lookups if i < len(results)))


async def run(archive, output, profile):
    if not __debug__:
        raise RuntimeError("Run with assertions enabled to validate the comparison")
    model, thinking, effort = PROFILES[profile]
    cases = json.loads((archive / "cases.json").read_text())
    fillers = {n: json.loads((archive / f"gemma035/filler-{n}.json").read_text()) for n in (180, 290)}
    baseline = json.loads((archive / (("gemma035/" if thinking else "") + profile + ".json")).read_text())
    assert digest([cases, fillers[180 if profile == "gemmaOff" else 290]]) == baseline["fixtures"]
    runner = SandboxPool.configured()
    if not runner or not runner.available or not tool_loop.SANDBOX_CHAT_JSON:
        raise RuntimeError("The installed Sandbox Pool and chat.json must be available")
    output.mkdir(exist_ok=True, parents=True)
    async with httpx.AsyncClient(base_url="http://127.0.0.1:8011", trust_env=False, timeout=100) as client:
        settings = load_settings()["llm_pool"]
        pool = LLMPool(client, model, reasoning_defaults=settings["reasoning_defaults"],
                       use_recommended_decoding=settings["use_recommended_decoding"])
        entry = (await pool.chat_models())[model]
        assert entry["is_loaded"] and entry["resolved_backend"] == "vllm_serve" and not entry["remote"]
        controls = await reply_controls(pool, model, thinking, effort, include_remote=False)
        controls.pop("tool_loop_reasoning")  # Match the original baseline, which replayed every round.
        params = {k: entry["definition"].get(k) for k in baseline["settings"]}
        assert params == baseline["settings"], params
        assert controls == {**baseline["controls"], "context_limit_tokens": params["vllm_max_model_len"]}, controls
        meta = dict(model=model, controls=controls, settings=params,
                    fixtures={n: digest([cases, f]) for n, f in fillers.items()})
        info = output / f"{profile}.json"
        if info.exists():
            assert info.read_text() == compact(meta)
        else:
            info.write_text(compact(meta))
        extra = {} if thinking else {key: value async for key, value in large_samples(
            output / "large.json", runner, fillers[290][0])}
        path = output / f"{profile}.jsonl"
        done = {r["id"]: r["fixture"] for r in map(json.loads, path.read_text().splitlines())} if path.exists() else {}
        with path.open("a", buffering=1) as log:
            for j, (key, rows, condition, trigger) in enumerate(schedule(archive, profile), 1):
                name = f"{key}-{rows}-{condition}"
                sample = extra.get(key) or fixture(cases, fillers[rows], key)
                if name in done:
                    assert done[name] == digest(sample), "The recorded chat changed during a run"
                    continue
                result = await trial(pool, runner, controls, sample, condition, trigger)
                if key in EXTRA:
                    first = result["steps"][0]
                    assert first["visible"] == (condition == "full-off" or key in ("recent", "visible"))
                    if condition != "full-off":
                        assert first["omitted"] and (("web_search" if key == "search" else "bash")
                                                     in first["omitted"]) == (key != "recent")
                log.write(compact(dict(id=name, order=j, case=key, rows=rows, condition=condition, trigger=trigger,
                                       fixture=digest(sample), **result)) + "\n")
                print(profile, j, name, result["status"], result["full_from"], result["seconds"], flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("profile", choices=PROFILES)
    asyncio.run(run(**vars(parser.parse_args())))
