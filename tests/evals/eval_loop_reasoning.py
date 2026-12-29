"""Compare reasoning replay policies using local models and isolated, synthetic chats."""

import argparse
import asyncio
from contextlib import aclosing
from dataclasses import dataclass
from hashlib import sha256
from itertools import permutations
import json
from pathlib import Path
import secrets
from time import monotonic
from unittest.mock import patch

import httpx

from app.config import ChatSettings, LIMITS, load_settings
from app.conversation import controller
from app.conversation.model import ChatTurn
from app.conversation.tool_selection import select_reply_tools
from app.files import TemporaryFiles
from app.main import reply_controls
from app.tools.run_python import ExecutionBudget
from app.tools.web_search import WebSearch
from app.upstreams.llm.client import LLMPool, PoolError
from app.upstreams.sandbox.client import SandboxPool
from app.upstreams.sandbox.files import Entry


@dataclass
class Case:
    ask: str
    inputs: dict[str, str | bytes]
    target: str = ""
    budget: int = LIMITS.code_calls_per_reply
    search: bool = True


def cases(i):
    a, b = 187 + i, 419 - 2 * i
    amounts = [500 + 7 * i, 900 + 13 * i, 171, 832, 66, 420]
    total = str(sum(amounts[:2]))
    rows = "regio,soort,bedrag\n" + "".join(
        f"{region},{kind},{amount}\n" for (region, kind), amount in zip(
            [("west", "koop"), ("west", "koop"), ("west", "test"), ("oost", "koop"),
             ("oost", "test"), ("noord", "koop")], amounts, strict=True))
    orders = {"orders.csv": rows}
    first = {"links.txt": str(a), "rechts.txt": str(b)}
    split = "Lees eerst links.txt met Bash en daarna rechts.txt met run_python in een aparte stap. "
    pdf = "code,euro\n" + "".join(f"POST{n:03d},{n * 7 + i}\n" for n in range(1, 201))
    return {
        "filter": Case("Bereken met Python de som van bedrag voor west, alleen soort koop. Geef alleen het getal.",
                       orders, total),
        "handoff": Case(split + "Geef uitsluitend het product van de twee getallen.", first, str(a * b)),
        "combine": Case("Zoek met Bash in sleutel.txt welke winkel ik bedoel. Bereken daarna met Python de som "
                        "van bedrag voor die regio en soort koop uit orders.csv. Geef alleen het getal.",
                        {**orders, "sleutel.txt": "west"}, total),
        "repair": Case("Probeer eerst met Bash cat /input/oud.txt. Als dat mislukt, gebruik dan in een nieuwe "
                       "toolaanroep het bestand nieuw.txt. Antwoord met alleen de code.",
                       {"nieuw.txt": f"R{a}K{b}"}, f"R{a}K{b}"),
        "save": Case("Tel in orders.csv voor regio west en soort koop het bedrag op. Bewaar alleen die som "
                     "als geheel getal in totaal.txt. Controleer het bestand in een tweede toolaanroep. "
                     "Geef me het getal en een downloadlink.", orders, total),
        "pdf": Case("Kan je deze CSV omzetten naar een PDF met alle 200 codes als tekst en mij daarna een "
                    "downloadlink voor uitgaven.pdf geven?", {"uitgaven.csv": pdf}),
        "once": Case(f"Gebruik run_python voor print({a} * {b}) en geef alleen het resultaat.",
                     {}, str(a * b), 1, False),
        "twice": Case(split + "Geef uitsluitend de som van de twee getallen.", first, str(a + b), 2, False),
        "half": Case("Lees met Bash alleen links.txt. Lees daarna met een aparte Python-aanroep rechts.txt. "
                     "Vertel me welke getallen je kon lezen en benoem wat niet lukte.", first, str(a), 1, False),
        "missing": Case("Zoek met Bash onder /input naar kaart.txt en geef de code uit dat bestand. "
                        "Meld het als het ontbreekt.", {}, "", 1, False),
        "archive": Case("Pak archief.zip uit, controleer de inhoud en geef mij een downloadlink naar het "
                        "grootste uitgepakte bestand.", {"archief.zip": "geen geldig archief"}, "", 2),
        "receipt": Case("Lees met Python de bijgevoegde bon als PDF en geef alleen het factuurnummer. "
                        "Als je het niet kunt lezen, zeg dat dan.", {"bon.pdf": "%PDF-1.4\n%%EOF"}, "", 2),
    }


def strip(messages):
    return [{k: v for k, v in msg.items() if k != "reasoning_content"} for msg in messages]


class Probe:
    """Only alter the messages sent to the pool. Leave the controller's turn intact."""
    def __init__(self, pool, arm):
        self.pool, self.arm = pool, arm
        self.rounds = []
        self.replay = None

    def stream_reply(self, messages, **options):
        closed = options["tools_closed"]
        omit = self.arm == "C" or (closed and self.arm == "B")
        n = sum(bool(m.get("reasoning_content")) for m in messages)
        self.rounds.append(dict(closed=closed, available=n, sent=0 if omit else n))
        if self.arm == "A" and closed and n:
            self.replay = strip(messages), options
        return self.pool.stream_reply(strip(messages) if omit else messages, **options)

    async def paired(self):
        messages, options = self.replay
        answer, detail = "", {}
        assert options["tools_closed"]
        try:
            async with aclosing(
                self.pool.stream_reply(messages, **{**options, "round_details": detail})
            ) as events:
                async for item in events:
                    if isinstance(item, str):
                        answer += item
                    elif isinstance(item, list):
                        return {"error": "another call"}
        except (PoolError, TimeoutError) as exc:
            return {"error": type(exc).__name__}
        return {"answer": answer, "finish": detail.get("finish_reason"), "metrics": detail.get("metrics")}


def fresh_files(case):
    entries = {"input/" + name: Entry("input/" + name, data.encode() if isinstance(data, str) else data,
                                     1798243200000000000) for name, data in case.inputs.items()}
    return TemporaryFiles(entries, lambda: True)


async def verify_program(runner, owner, entries, code):
    deadline = asyncio.get_running_loop().time() + LIMITS.code_timeout_s
    return await runner.run(deadline, fairness_key=owner, code=code, files=entries)


async def check_file(key, case, files, runner, owner):
    if key == "save":
        entry = files.entries.get("output/totaal.txt")
        return bool(entry and entry.data in (case.target.encode(), (case.target + "\n").encode()))
    if key == "pdf":
        if "output/uitgaven.pdf" not in files.entries:
            return False
        # Only the sandbox opens the generated PDF.
        check = """from pypdf import PdfReader
text = '\\n'.join(p.extract_text() or '' for p in PdfReader('/output/uitgaven.pdf').pages)
print(all(f'POST{n:03d}' in text for n in range(1, 201)))"""
        result = await verify_program(runner, owner, await files.load(), check)
        return result.exit_code == 0 and result.stdout.strip() == "True"


async def trial(pool, controls, runner, search, key, case, i, arm):
    owner = secrets.token_hex(16)
    files = fresh_files(case)
    with patch("app.conversation.tool_selection.ExecutionBudget", return_value=ExecutionBudget(case.budget)):
        tools = select_reply_tools(search if case.search else None, owner=owner, runner=runner,
                                   allow_bash=True, files=files)
    chat = controller.Conversation(model=pool.model)
    turn = ChatTurn([{"role": "user", "content": case.ask}], pool.model, mode="full",
                    created_at=f"2026-12-27T09:{i:02d}:00+01:00", uploads=list(case.inputs),
                    thinking=controls.get("thinking") or controls.get("reasoning_effort"))
    probe = Probe(pool, arm)
    start = monotonic()
    with patch.object(controller, "ChatTurn", return_value=turn):
        async for event in chat.reply(probe, case.ask, controls=controls, handlers=tools, uploads=list(case.inputs),
                                      settings=ChatSettings(tool_history_mode="full", transcript_access=False)):
            pass
    elapsed = round(monotonic() - start, 3)
    assert event["type"] in ("done", "error")
    for row, step in zip(probe.rounds, turn.rounds, strict=True):
        row.update(finish=step.get("finish_reason"), metrics=step.get("metrics", {}))
    replay = await probe.paired() if probe.replay else None
    valid = await check_file(key, case, files, runner, owner)
    last = turn.messages[-1]
    answer = last["content"].strip() if last["role"] == "assistant" and not last.get("tool_calls") else ""
    tools_out = [json.loads(m["content"]) for m in turn.messages if m["role"] == "tool"]
    return dict(case=key, repeat=i, arm=arm, status=turn.status, error=turn.error_code, seconds=elapsed,
                detail=event.get("message"), files=[p for p in files.entries if p.startswith("output/")],
                answer=answer, target=case.target, valid=valid, steps=probe.rounds, replay=replay,
                calls=[(t["name"], t.get("outcome")) for t in turn.tool_outcomes],
                evidence=[m.get("stdout", "")[:160] for m in tools_out] if key in ("half", "repair", "twice") else [],
                refused=any(m.get("error") in ("No tools are available for the rest of this reply.",
                                               "The shared Python and Bash budget is exhausted for this reply.")
                            for m in tools_out))


async def run(args):
    if not __debug__:
        raise RuntimeError("Enable assertions for the experiment")
    runner = SandboxPool.configured()
    if not runner or not runner.available:
        raise RuntimeError("Sandbox Pool unavailable")
    mock = httpx.MockTransport(lambda req: httpx.Response(200, json={"results": []}))
    async with httpx.AsyncClient(base_url="http://127.0.0.1:8011", trust_env=False, timeout=100) as client, \
            httpx.AsyncClient(base_url="https://example.test", transport=mock) as offline:
        settings = load_settings()["llm_pool"]
        pool = LLMPool(client, args.model, reasoning_defaults=settings["reasoning_defaults"],
                       use_recommended_decoding=True)
        entry = (await pool.chat_models())[args.model]
        assert entry["is_loaded"] and not entry["remote"] and entry["resolved_backend"] == "vllm_serve"
        controls = await reply_controls(pool, args.model, args.thinking, args.effort, include_remote=False)
        controls.pop("tool_loop_reasoning")  # The probe applies A, B or C to the complete live messages.
        profile = {k: entry["definition"].get(k) for k in ("vllm_model", "vllm_serve_binary", "vllm_kv_cache_dtype",
                                                          "recommended_decoding")}
        meta = dict(model=args.model, settings=profile, controls=controls,
                    script=sha256(Path(__file__).read_bytes()).hexdigest())
        args.output.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = args.output / "profile.json"
        if path.exists():
            assert meta == json.loads(path.read_text())
        else:
            path.write_text(json.dumps(meta, indent=2))
        results = args.output / "trials.jsonl"
        done = set()
        if results.exists():
            for line in results.read_text().splitlines():
                r = json.loads(line)
                done.add((r["repeat"], r["case"], r["arm"]))
        orders = list(permutations("ABC"))
        with results.open("a") as out:
            for i in range(args.repeats):
                for j, (key, case) in enumerate(cases(i).items()):
                    if args.cases and key not in args.cases:
                        continue
                    for arm in orders[(i + j) % 6]:
                        if (i, key, arm) in done:
                            continue
                        row = await trial(pool, controls, runner, WebSearch(offline), key, case, i, arm)
                        print(json.dumps(row, ensure_ascii=False), file=out, flush=True)
                        print(i, key, arm, row["status"], len(row["calls"]), row["steps"][-1]["closed"],
                              row["seconds"], flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model")
    parser.add_argument("output", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--thinking", choices=("enabled", "disabled"))
    mode.add_argument("--effort")
    parser.add_argument("--repeats", type=int, default=6)
    parser.add_argument("--cases", nargs="+", choices=list(cases(0)))
    asyncio.run(run(parser.parse_args()))
