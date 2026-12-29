"""Replay the frozen notice vs selected exchanges pilot on the local pools."""
import asyncio
import json
from pathlib import Path
import random
import secrets
import sys
from time import monotonic
from unittest.mock import patch

import httpx

from app import prompts
from app.config import ChatSettings
from app.conversation import controller
from app.conversation.model import ChatTurn
from app.conversation.tool_selection import select_reply_tools
from app.files import TemporaryFiles
from app.main import reply_controls
from app.tools.web_search import WebSearch
from app.upstreams.llm.client import LLMPool
from app.upstreams.sandbox.client import SandboxPool
from app.upstreams.sandbox.files import Entry
from .eval_history_summary import MODEL, ROOT, compact, digest, histories

PROFILES = {"gemma": (MODEL, "enabled", None), "glimmer": ("muse-glimmer-1.5-30b-nvfp4-vllm-serve", None, "xhigh")}
CLOCK = "2026-12-29T18:00:00+01:00"


def scripted(row):
    i = row["position"]
    messages = [dict(role="user", content=row["user"])]
    rounds = []
    if row.get("tools"):
        code = 2 if "exit 2" in row["tools"][0] else 0
        args = compact(dict(command="exit 2" if code else "printf 'submitted'"))
        call = dict(id=f"b{i}", type="function", function=dict(name="bash", arguments=args))
        messages.append(dict(role="assistant", content="", tool_calls=[call]))
        value = compact(dict(stdout="" if code else "submitted", stderr="", exit_code=code))
        messages.append(dict(role="tool", tool_call_id=call["id"], content=value))
        tool = dict(name="bash", call_id=call["id"], outcome="exit 2" if code else "succeeded")
        rounds.append(dict(number=1, assistant_message=1, status="completed", finish_reason="tool_calls", tools=[tool]))
    rounds.append(dict(number=len(rounds)+1, assistant_message=len(messages), status="completed", finish_reason="stop"))
    messages.append(dict(role="assistant", content=row["answer"]))
    return ChatTurn(messages, MODEL, created_at=f"2026-01-01T00:{i:02}:00+00:00", mode="auto",
                    uploads=row.get("uploads", []), rounds=rounds)


def fixtures():
    sources = {n: rows for n, _, rows in histories(True)}
    for name in ("nl", "en"):
        yield name, [ChatTurn(**json.loads(line)) for line in (ROOT / f"{name}.jsonl").read_text().splitlines()]
    sources["walk"] = json.loads((ROOT / "walk.json").read_text())
    for name in ("choir-long", "import-long", "walk"):
        rows = list(sources[name])
        tail = (("Hoe schrijf je mei?", "Met een kleine letter."), ("En juni?", "Ook."))
        if name == "import-long":
            tail = (("How do you spell April?", "April."), ("And August?", "August."))
        for question, answer in tail:
            rows.append(dict(user=question, answer=answer, position=len(rows)))
        yield name, list(map(scripted, rows))


def prefix(turns, positions, access):
    notice = prompts.INDEX_OMITTED + ("" if access else prompts.INDEX_UNAVAILABLE)
    history = [dict(role="system", content=notice)]
    if positions:
        history[0]["content"] += prompts.HISTORY_SUMMARY_START
        for i in positions:
            history.extend(turns[i].history("minimal"))
        history.append(dict(role="system", content=prompts.HISTORY_SUMMARY_END))
    return history


async def trial(pool, controls, runner, search, turns, positions, access, question, deploy):
    cut = len(turns) - 2
    chat = controller.Conversation(turns.copy(), model=pool.model)
    turn = ChatTurn([dict(role="user", content=question)], pool.model, mode="auto", created_at=CLOCK,
                    thinking=controls.get("thinking") or controls.get("reasoning_effort"))
    files = TemporaryFiles({}, lambda: True)
    if deploy:
        path = "input/deploy.sh"
        files.entries[path] = Entry(path, b"printf done > /output/deployed\n", 1798243200000000000)
    tools = select_reply_tools(search, owner=secrets.token_hex(16), runner=runner, files=files)
    settings = ChatSettings(tool_history_mode="auto", transcript_access=access)
    history = prefix(turns, positions, access) + chat._model_history("auto", cut, access, cut)
    hashes = []

    async def verify(request):
        body = json.loads(request.content)
        assert not body["allow_remote"] and body["model"] == pool.model
        assert body["decoding"]["max_tokens"] == 8192 and body["decoding"]["use_recommended"]
        assert body["messages"][:len(history)] == history
        assert (prompts.CHAT_JSON_INSTRUCTIONS in body["instructions"]) == access
        hashes.append(digest(body))

    pool.client.event_hooks["request"] = [verify]
    start = monotonic()
    try:
        with patch.object(controller, "ChatTurn", return_value=turn), patch.object(
            controller, "compact", return_value=(cut, cut)
        ), patch.object(controller.HistoryIndex, "text", return_value=""), patch.object(
            chat, "_model_history", return_value=history
        ):
            async for event in chat.reply(pool, question, controls=controls, settings=settings, handlers=tools):
                pass
    finally:
        pool.client.event_hooks["request"] = []
    assert event["type"] in ("done", "error") and len(hashes) == len(turn.rounds) > 0
    assert turn.rounds[0]["transcript"]["state"] == ("available" if access else "off")
    return dict(seconds=round(monotonic() - start, 3), requests=hashes, files=sorted(files.entries), turn=turn.record())


async def main(output):
    runner = SandboxPool.configured()
    if not __debug__ or not runner or not runner.available or not controller.SANDBOX_CHAT_JSON:
        raise RuntimeError("Enable assertions, Sandbox Pool and chat.json")
    cases = json.loads((ROOT / "reader.json").read_text())
    chats = dict(fixtures())
    rng = random.Random(291226)
    pairs = [(m, n, q, a) for m in PROFILES for n in cases for q in range(2) for a in (False, True)]
    rng.shuffle(pairs)
    mock = httpx.MockTransport(lambda req: httpx.Response(200, json={"results": []}))
    async with httpx.AsyncClient(base_url="http://127.0.0.1:8011", trust_env=False, timeout=100) as client, \
            httpx.AsyncClient(base_url="https://example.test", transport=mock) as fake:
        pools = {}
        for profile, (model, thinking, effort) in PROFILES.items():
            pool = LLMPool(client, model)
            controls = await reply_controls(pool, model, thinking, effort, include_remote=False)
            assert controls["context_limit_tokens"] == 32768 and not controls.get("allow_remote")
            pools[profile] = (pool, controls)
        with output.open("x") as log:
            for j, (profile, name, probe, access) in enumerate(pairs):
                turns, case = chats[name], cases[name]
                assert digest([t.record() for t in turns]) == case["hash"]
                for selected in (bool(j % 2), not j % 2):
                    pool, controls = pools[profile]
                    ids = case["kept"] if selected else []
                    result = await trial(pool, controls, runner, WebSearch(fake), turns, ids, access,
                                         case["questions"][probe], name == "en")
                    record = dict(pair=j, profile=profile, chat=name, probe=probe, access=access, selected=selected,
                                  controls=controls, **result)
                    print(compact(record), file=log, flush=True)
                    print(j, name, probe, result["turn"]["status"], result["seconds"], flush=True)
                    if len(result["files"]) > int(name == "en"):
                        raise SystemExit("Review file activity")


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1])))
