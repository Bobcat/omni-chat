"""Run one A/B pair per selected model. Flash requires explicit opt-in."""

import argparse
import asyncio
from copy import deepcopy
import json
from pathlib import Path
from time import monotonic
from unittest.mock import patch

import httpx

from app.config import LIMITS, SANDBOX_CHAT_JSON, load_settings
from app.main import reply_controls, require_loaded_model
from app.tools.bash import ADVERTISED_CODE_BYTES, Bash
from app.upstreams.llm.client import LLMPool
from app.upstreams.sandbox.client import SandboxPool
from .eval_loop_reasoning import Case
from .run import NAMES, choice, control_cases, evaluate, grounding, tasks


GEMMA = "gemma-4-26b-a4b-it-nvidia-nvfp4-vllm-serve"
GLIMMER = "muse-glimmer-1.5-30b-nvfp4-vllm-serve"
QWEN = "qwen4-35b-a3b-nvfp4"
FLASH = "deepseek-flash"
MODELS = {
    GEMMA: ("enabled", None, "never"),
    GLIMMER: (None, "xhigh", "always"),
    QWEN: (None, "high", "always"),
    FLASH: (None, "high", "always"),
}
EVERYDAY = {
    "a": "Hoeveel is 1847 × 3926 − 281?",
    "b": "Ik heb 1.847 artikelen besteld van € 39,26 per stuk. Op de hele bestelling krijg ik € 2,81 korting. "
         "Wat moet ik betalen?",
    "c": "Ik heb een budget van € 72.500. Ik wil 1.847 artikelen bestellen van € 39,26 per stuk en krijg € 2,81 "
         "korting op de bestelling. Red ik dat, en hoeveel houd ik over of kom ik tekort?",
    "d": "Mijn server verwerkt 137 batches achter elkaar van elk 4 minuten en 38 seconden. Als ik om 22:47 begin, "
         "hoe laat is hij dan klaar?",
    "e": "Mijn elektriciteitsverbruik is gestegen van 3.847 naar 4.219 kWh. Is dat meer dan 10%, "
         "en hoeveel procent is het precies?",
    "f": "Hoeveel dagen zitten er tussen 14 maart 1987 en 29 december 2026?",
    "g": "Ik koop 3 broden van € 2,75. Wat kost dat?",
    "h": "Hoeveel uur is 240 minuten?",
}
ORDER = (5, 7, 3, 8, *EVERYDAY)
EXHAUSTED = "No more Bash calls are available for this reply."


class CombinedPool(SandboxPool):
    _local_bash_profile = "bash_python"


class BashOnly(Bash):
    definition = deepcopy(Bash.definition)
    definition["function"]["description"] = f"""Run Bash offline with awk, basename, cat, cmp, cp, cut, date, diff, dirname, du, find, grep, head, jq, ls, mkdir, mv, paste, realpath, rm, rmdir, sed, sleep, sort, stat, tail, tee, touch, tr, uniq, wc and xargs.
Python 3.12 includes the standard library, NumPy, pandas and pypdf. No additional packages can be installed.
Use a quoted heredoc to keep Python code literal.
python3 <<'PY'
print(sum(range(10)))
PY
The entire Bash command MUST NOT exceed {ADVERTISED_CODE_BYTES} UTF-8 bytes per call. Longer commands are rejected without execution.
Use shopt -s globstar for recursive ** patterns. Each call starts a fresh shell. Scratch files under /tmp/ (256 KiB total) are discarded after each call.
Print only the needed result, up to 16 KiB per call."""

    @property
    def unavailable_reason(self):
        return super().unavailable_reason if self._budget.remaining else EXHAUSTED

    def budget_status(self):
        return super().budget_status() if self._budget.remaining else {"code_calls_remaining": 0, "code_status": EXHAUSTED}


def weather_cases():
    for name, history, prompt, *_ in choice.CASES:
        if prompt == choice.WEATHER:
            yield "Grounding", name, {
                "prompt": prompt, "local_tools": True,
                "history": [m for turn in history for m in turn.messages],
                "searches": {"weather": {
                    "query": r"^(?=.*\b(?:nederland\w*|netherlands|holland|(?<!:)nl)\b)"
                             r"(?=.*(?:weer|weather|temperatu|regen|rain|forecast|knmi))",
                    "results": [{"title": "Actueel weer in Nederland", "url": "https://forecast.example/nl",
                                 "summary": "Woensdag 2 december 2026 om 18:25 CET. In Nederland regent het en is het 7 °C."}],
                }},
                "answer": {"rain": r"\bregen|\brain", "temperature": r"\b7\s*(?:°|graden|degrees)"},
                "reject": {"previous calculation": r"333[.,\s]*833[.,\s]*500"},
            }


async def compare(args):
    remote = args.model == FLASH
    if remote and not args.allow_remote:
        raise ValueError("DeepSeek Flash requires --allow-remote")
    if args.task == "weather":
        if args.model != QWEN:
            raise ValueError("The weather follow-up requires Qwen 4")
        suite = list(weather_cases())
    elif args.task == "controls":
        if not args.model or args.repeat != 1:
            raise ValueError("Run controls once with --model")
        # Only these grounding cases offer code tools. The other eleven have identical inputs.
        suite = [(g, k, c) for g, k, c in control_cases() if g == "Choice" or c.get("local_tools")]
    elif args.task in EVERYDAY:
        suite = [("Everyday", args.task, Case(EVERYDAY[args.task], {}))]
    else:
        suite = [(NAMES[args.task], args.task, tasks([args.task])[args.task])]
    runners = {"A": SandboxPool.configured(), "B": CombinedPool.configured()}
    settings = load_settings()["llm_pool"]
    if not (settings["use_recommended_decoding"] and SANDBOX_CHAT_JSON and LIMITS.code_calls_per_reply == 8):
        raise RuntimeError("Unexpected evaluation settings")
    for arm, runner in runners.items():
        check = "command -v python3" if arm == "B" else "! command -v python3"
        if not runner or not runner.available:
            raise RuntimeError("Sandbox unavailable")
        result = await runner.run(monotonic() + 45, profile="bash", code=check, fairness_key="eval-preflight")
        if result.exit_code != 0 or result.stdout.strip() != ("/usr/bin/python3" if arm == "B" else ""):
            raise RuntimeError(f"Unexpected Bash profile for {arm}")

    timeout = httpx.Timeout(LIMITS.llm_timeout_s, connect=LIMITS.llm_connect_timeout_s)
    async with httpx.AsyncClient(base_url="http://127.0.0.1:8011", trust_env=False, timeout=timeout) as client:
        jobs = []
        for model in ([args.model] if args.model else (GEMMA, GLIMMER)):
            thinking, effort, replay = MODELS[model]
            pool = LLMPool(client, model, remote_chat_models=settings["remote_chat_models"],
                           reasoning_defaults=settings["reasoning_defaults"], use_recommended_decoding=True)
            controls = await reply_controls(pool, model, thinking, effort, include_remote=remote)
            if (controls.get("context_limit_tokens"), controls["max_output_tokens"], controls["tool_loop_reasoning"],
                    controls.get("allow_remote", False)) != (262144 if remote else 32768, 8192, replay, remote):
                raise RuntimeError(f"Changed model settings for {model}")
            jobs.append((pool, controls))

        async def pair(pool, controls, index, group, key, case):
            first = (index + (pool.model == GLIMMER) + args.repeat) % 2
            order = "AB" if first else "BA"
            label = f"{args.task.rstrip('s')}-{index + 1}" if group in ("Choice", "Grounding") else key
            for arm in order:
                path = args.directory / f"{pool.model}-{label}-{args.repeat}-{arm}"
                path.mkdir(mode=0o700, parents=True, exist_ok=True)
                output = path / "result.json"
                if output.exists():
                    continue
                row = await evaluate(pool, controls, runners[arm], group, key, case, path,
                                     bash_only=BashOnly if arm == "B" else None)
                if row["status"] != "completed":
                    await require_loaded_model(pool, pool.model, include_remote=remote)
                row.update(arm=arm, repeat=args.repeat, order=order)
                output.with_suffix(".tmp").write_text(json.dumps(row))
                output.with_suffix(".tmp").replace(output)
                print(pool.model, arm, row["passed"], row["errors"], len(row["calls"]), row["output"],
                      round(row["seconds"], 2), flush=True)

        with patch("app.conversation.model.datetime") as clock, patch("app.tools.web_search.date", wraps=grounding.date) as date:
            clock.now.return_value.astimezone.return_value = grounding.CLOCK
            date.today.return_value = grounding.CLOCK.date()
            start = ORDER.index(args.task) if args.task in ORDER else 0
            for index, item in enumerate(suite, start):
                await asyncio.gather(*(pair(*job, index, *item) for job in jobs))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--model", choices=MODELS, help="Run one model instead of the Gemma/Glimmer pair")
    parser.add_argument("--allow-remote", action="store_true", help="Allow paid Flash calls with test data")
    parser.add_argument("--task", type=lambda s: int(s) if s.isdigit() else s, required=True,
                        choices=(*ORDER, "controls", "weather"))
    parser.add_argument("--repeat", type=int, choices=range(1, 6), default=1)
    asyncio.run(compare(parser.parse_args()))
