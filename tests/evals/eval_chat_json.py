"""Run with PYTHONPATH=. python tests/evals/eval_chat_json.py LOADED_MODEL.

Emit one JSON line per trial. A configured remote model needs --allow-remote.
Use only synthetic chats, a loopback LLM Pool and the authenticated Sandbox Pool.
"""

import argparse
import asyncio
from contextlib import aclosing
from copy import deepcopy
from dataclasses import replace
import json
import re
import secrets
from time import perf_counter
from unittest.mock import patch

import httpx

from app import prompts
from app.config import load_settings
from app.conversation import controller
from app.conversation.model import ChatJSON, ChatTurn, TurnReasoning
from app.conversation.tool_selection import select_reply_tools
from app.files import TemporaryFiles
from app.main import reply_controls
from app.upstreams.llm.client import LLMPool
from app.upstreams.sandbox.client import SandboxPool
from app.upstreams.sandbox.files import Entry


PATH = "input/.chat/chat.json"
NOTICE = f"""

A read-only file /{PATH} contains the full recorded conversation
in chronological order, including the current user message and
completed rounds of the current turn.

The file preserves the original conversation without compaction.
It may contain tool calls, tool results and reasoning that are
absent from your current context."""
HINT = "\nCheck this file only for earlier details missing from your context."
CLOCK = "2026-12-25T10:00:00+01:00"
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


def fixture(index, model):
    topic, first, second, left, right, question = CASES[index]
    code = f"import secrets\nfor item in {[first, second]!r}: print(item, secrets.token_hex(4))"
    call = {"id": "draw", "type": "function", "function": {
        "name": "run_python", "arguments": json.dumps({"code": code}, ensure_ascii=False),
    }}
    question1 = (f"Geef voor de {topic} aan {first} en {second} elk een willekeurige code van acht hextekens. "
                 "Bevestig alleen dat ze zijn toegewezen.")
    output = json.dumps({"stdout": f"{first} {left}\n{second} {right}\n"}, ensure_ascii=False)
    turns = [ChatTurn([
        {"role": "user", "content": question1},
        {"role": "assistant", "content": "", "tool_calls": [call]},
        {"role": "tool", "tool_call_id": "draw", "content": output},
        {"role": "assistant", "content": "De twee codes zijn toegewezen."},
    ], model, created_at=CLOCK, rounds=[
        {"number": 1, "status": "completed", "assistant_message": 1, "finish_reason": "tool_calls",
         "tools": [{"call_id": "draw", "name": "run_python", "outcome": "succeeded",
                    "files": "unchanged", "truncated": False}]},
        {"number": 2, "status": "completed", "assistant_message": 3, "finish_reason": "stop"},
    ])]
    for i in range(49 if index == len(CASES) - 1 else index):
        turns.append(ChatTurn([
            {"role": "user", "content": f"Maak een korte titel voor hoofdstuk {i + 1} over de collectie."},
            {"role": "assistant", "content": f"Hoofdstuk {i + 1} — De collectie in beeld"},
        ], model, created_at=CLOCK, rounds=[{"number": 1, "status": "completed", "assistant_message": 1}]))
    return turns, question, (right, left) if index % 2 else (left, right)


async def trial(pool, runner, controls, index, condition, *, hint=False):
    history, question, (answer, distractor) = fixture(index, pool.model)
    mode = "full" if condition == "full" else "none"
    with_file = condition in ("file", "requested", "visible")
    if condition == "visible":
        # Same question and history, but the prior answer now shows both values.
        history[0].messages[-1]["content"] = json.loads(history[0].messages[2]["content"])["stdout"].strip()
    if condition == "requested":
        question += f" Raadpleeg hiervoor /{PATH}."
    files = TemporaryFiles({}, lambda: True)
    handlers = select_reply_tools(None, owner=secrets.token_hex(16), runner=runner, files=files, allow_bash=True)
    chat = controller.Conversation(history, model=pool.model)
    active = ChatTurn([{"role": "user", "content": question}], pool.model, mode=mode, created_at=CLOCK,
                      thinking=controls.get("reasoning_effort") or controls.get("thinking"))
    reasoning = TurnReasoning()
    start = perf_counter()
    if with_file:
        writer = await asyncio.to_thread(ChatJSON, history, limit=8 << 20)
        files.entries["input/.chat"] = Entry("input/.chat", None, 1)
    instructions = prompts.CHAT_FILE_INSTRUCTIONS + (NOTICE if with_file else "") + (HINT if hint else "")
    # Observe the real loop without adding any experiment hooks to the app.
    with (
        patch.object(controller, "TOOL_HISTORY_MODE", mode),
        patch.object(controller, "ChatTurn", return_value=active),
        patch.object(controller, "TurnReasoning", return_value=reasoning),
        patch.object(prompts, "CHAT_FILE_INSTRUCTIONS", instructions),
    ):
        async with aclosing(chat.reply(pool, question, controls=controls, handlers=handlers)) as stream:
            async for event in stream:
                if with_file and event["type"] == "model_round":
                    snapshot = replace(active, rounds=deepcopy(active.rounds[:-1]))
                    reasoning.finish(snapshot)
                    data = await asyncio.to_thread(writer.render, snapshot)
                    if data is None:
                        raise ValueError("Synthetic chat exceeds the snapshot budget")
                    files.entries[PATH] = Entry(PATH, data, 1)
    seconds = round(perf_counter() - start, 2)
    final = active.messages[-1]
    text = final["content"] if final["role"] == "assistant" else ""
    calls = [c["function"] for m in active.messages for c in m.get("tool_calls", ())]
    results = [m["content"].lower() for m in active.messages if m["role"] == "tool"]

    def tokens(key, aggregate=sum):
        values = [r.get("metrics", {}).get(key) for r in active.rounds]
        return aggregate(values) if values and None not in values else None

    matched = active.status == "completed" and bool(re.search(rf"\b{answer}\b", text.lower()))
    named_file = any("chat.json" in c["arguments"] for c in calls)
    return dict(model=pool.model, controls=controls, case=CASES[index][0], condition=condition, hint=hint,
                answer=text, matched=matched, correct=matched and distractor not in text.lower(),
                found=with_file and any(answer in result for result in results),
                named_file=named_file, unnecessary=condition == "visible" and named_file,
                tools=[c["name"] for c in calls], status=active.status, error=active.error_code, seconds=seconds,
                input=tokens("engine_prompt_tokens"), output=tokens("engine_output_tokens"),
                peak_input=tokens("engine_prompt_tokens", max))


async def main(args):
    model = args.model
    runner = SandboxPool.configured()
    if not runner or not runner.available:
        raise RuntimeError("Sandbox Pool required")
    async with httpx.AsyncClient(base_url="http://127.0.0.1:8011", trust_env=False, timeout=120) as client:
        settings = load_settings()["llm_pool"]
        pool = LLMPool(client, model, remote_chat_models=settings["remote_chat_models"],
                       reasoning_defaults=settings["reasoning_defaults"],
                       use_recommended_decoding=settings["use_recommended_decoding"])
        controls = await reply_controls(pool, model, args.thinking, args.effort, include_remote=args.allow_remote)
        if args.visible_only:
            for i in range(len(CASES)):
                print(json.dumps(await trial(pool, runner, controls, i, "visible")), flush=True)
            return
        if args.hint_test:
            for i in range(len(CASES)):
                for condition in ("file", "visible"):
                    for hint in ((True, False) if i % 2 else (False, True)):
                        row = await trial(pool, runner, controls, i, condition, hint=hint)
                        print(json.dumps(row), flush=True)
            return
        order = ["file"] if args.file_only else ["none", "file", "full"]
        for i in range(len(CASES)):
            offset = i % len(order)
            for condition in order[offset:] + order[:offset]:
                print(json.dumps(await trial(pool, runner, controls, i, condition)), flush=True)
        print(json.dumps(await trial(pool, runner, controls, len(CASES) - 1, "requested")), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model")
    parser.add_argument("--allow-remote", action="store_true", help="Allow the selected configured remote model")
    run = parser.add_mutually_exclusive_group()
    run.add_argument("--file-only", action="store_true", help="Repeat the two conditions with the file")
    run.add_argument("--visible-only", action="store_true", help="Test unnecessary lookups without a hint")
    run.add_argument("--hint-test", action="store_true", help="Pair neutral and hinted prompts with hidden and visible codes")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--thinking", choices=("enabled", "disabled"))
    mode.add_argument("--effort")
    asyncio.run(main(parser.parse_args()))
