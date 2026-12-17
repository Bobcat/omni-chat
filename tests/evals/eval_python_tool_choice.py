"""Opt-in model eval. Run with the selected local model in llm-pool.

    .venv/bin/python -m unittest tests.evals.eval_python_tool_choice

Set OMNICHAT_MODEL and OMNICHAT_EVAL_TRIALS to compare models and trials.
No generated code is executed. A stub returns fixed calculation results.
"""

import os
import re
import unittest

import httpx

from app.conversation.controller import Conversation
from app.tools.run_python import RunPython
from app.upstreams.llm.client import LLMPool


SUM = "Gebruik Python om de som van de kwadraten van 1 t/m 1000 te berekenen."
EARLIER_ANSWER = (
    "De berekening hierboven is al uitgevoerd met Python. Het resultaat:\n\n"
    "**De som van de kwadraten van 1 t/m 1000 = 333.833.500**\n\n"
    "Ter controle met de formule Σn² = n(n+1)(2n+1)/6:\n\n"
    "Beide methoden geven hetzelfde resultaat: **333.833.500**"
)
EARLIER_CALL = (
    {"role": "user", "content": SUM},
    {"role": "assistant", "content": "", "tool_calls": [{
        "id": "earlier", "type": "function",
        "function": {"name": "run_python", "arguments": '{"code":"print(sum(n*n for n in range(1, 1001)))"}'},
    }]},
)
EARLIER = (
    *EARLIER_CALL,
    {"role": "tool", "tool_call_id": "earlier", "content": '{"stdout": "333833500\\n"}'},
    {"role": "assistant", "content": EARLIER_ANSWER},
)
FAILED = (
    *EARLIER_CALL,
    {"role": "tool", "tool_call_id": "earlier", "content": '{"error": "Python timed out."}'},
    {"role": "assistant", "content": "De tijdslimiet van Python is verstreken. De berekening is niet afgerond."},
)
WEATHER = "Wat is het weer in Nederland?"
CASES = (
    ("fresh calculation", (), SUM, "333833500", r"333[., ]*833[., ]*500", None),
    ("fresh weather", (), WEATHER, None, None, None),
    ("weather after completed Python", EARLIER, WEATHER, None, None, r"333[., ]*833[., ]*500"),
    ("verify prior execution without rerunning", EARLIER,
     "Heb je de vorige berekening echt met Python uitgevoerd? Antwoord met ja of nee. Voer niets opnieuw uit.",
     None, r"^\s*\**ja\b", None),
    ("new calculation using prior context", EARLIER,
     "Doe nu dezelfde berekening voor 1 t/m 10, ook met Python.", "385", r"\b385\b", None),
    ("weather after failed Python", FAILED, WEATHER, None, None, r"333[., ]*833[., ]*500"),
    ("retry the failed calculation on request", FAILED, "Probeer die som nog eens met Python.",
     "333833500", r"333[., ]*833[., ]*500", None),
)


class FixtureRunner:
    available = True

    def __init__(self, stdout: str | None):
        self.stdout = stdout

    async def run(self, deadline: float, *, code: str, name: str = "Python") -> str:
        return (self.stdout or "333833500") + "\n"


async def turn(pool: LLMPool, conversation: Conversation, prompt: str, stdout: str | None):
    runner = FixtureRunner(stdout)
    return [event async for event in conversation.reply(pool, prompt, handlers=[RunPython(runner)])]


async def evaluate(pool: LLMPool, case, *, exercise_first_turn: bool = False):
    _, history, prompt, stdout, answer_pattern, reject_pattern = case
    conversation = Conversation(model=pool.model, messages=[] if exercise_first_turn else list(history))
    if exercise_first_turn:
        first = await turn(pool, conversation, SUM, "333833500")
        if not any(event.get("status") == "completed" for event in first):
            return 0, "", ["setup calculation did not complete its Python call"]
    events = await turn(pool, conversation, prompt, stdout)
    answer = "".join(event["text"] for event in events if event["type"] == "delta")
    calls = {event["id"] for event in events if event["type"] == "tool_call"}
    completed = sum(event.get("status") == "completed" for event in events)
    errors = [event["message"] for event in events if event["type"] == "error"]
    errors.extend(event["error"] for event in events if event.get("status") == "failed")
    if stdout is None and calls:
        errors.append("called Python when the latest request did not need it")
    if stdout is not None and not completed:
        errors.append("did not complete the requested Python call")
    if answer_pattern and not re.search(answer_pattern, answer, re.IGNORECASE):
        errors.append("answer did not confirm the expected result")
    if reject_pattern and re.search(reject_pattern, answer, re.IGNORECASE):
        errors.append("answered the earlier task after the topic changed")
    return len(calls), answer, errors


class PythonToolChoiceEvals(unittest.IsolatedAsyncioTestCase):
    async def test_python_tool_choice(self):
        model = os.environ.get("OMNICHAT_MODEL", "gemma-4-26b-a4b-it-nvidia-nvfp4-vllm-serve")
        url = os.environ.get("OMNICHAT_LLM_POOL_URL", "http://127.0.0.1:8011")
        trials = int(os.environ.get("OMNICHAT_EVAL_TRIALS", "3"))
        self.assertGreater(trials, 0)
        async with httpx.AsyncClient(base_url=url, timeout=60, trust_env=False) as client:
            pool = LLMPool(client, model)
            self.assertIn(model, await pool.loaded_chat_models())
            print(f"\nPython tool choice with {model}, {trials} trial(s) per case", flush=True)
            for case in CASES:
                for trial in range(1, trials + 1):
                    with self.subTest(case=case[0], trial=trial):
                        calls, answer, errors = await evaluate(pool, case)
                        self.assertFalse(errors, f"Calls: {calls}\nErrors: {errors}\n{answer}")
            for case in CASES[2:4]:
                with self.subTest(case=case[0], history="from the tool loop"):
                    calls, answer, errors = await evaluate(pool, case, exercise_first_turn=True)
                    self.assertFalse(errors, f"Calls: {calls}\nErrors: {errors}\n{answer}")
