"""Check consecutive Python rounds on a synthetic CSV with a loaded local model.

Run with the installed offline gVisor Python runner:

    .venv/bin/python -m unittest tests.evals.eval_python_csv

OMNICHAT_MODEL, OMNICHAT_LLM_POOL_URL and OMNICHAT_EVAL_TRIALS select the run.
The model's scripts run in separate sandboxes through the local runner socket.
The eval reruns the calculation with one changed invoice to check that the
result depends on the CSV in that sandbox.
"""

import asyncio
from io import BytesIO
import json
import os
import re
import unittest

import httpx

from app import prompts
from app.conversation.controller import Conversation
from app.tools.run_python import RunPython
from app.upstreams.llm.client import LLMPool
from app.upstreams.sandbox_pool.client import SandboxPool


CSV = (
    b"invoice_id,payment_state,amount_eur\n"
    b"a11,betaald,123.50\n"
    b"a12,open,700.05\n"
    b"a13,betaald,1000.25\n"
    b"a14,betaald,27.50\n"
)
UPDATED_CSV = CSV.replace(b"a13,betaald,1000.25\n", b"a13,betaald,1100.25\n")
QUESTION = (
    "Bekijk met run_python eerst de kolomnamen van de bijgevoegde CSV. "
    "Bereken daarna met run_python het totaal van de betaalde facturen. "
    "Geef het totaal in euro's."
)
TOTAL = r"\b1(?:[ .\u00a0\u202f]?151[.,]25|,151\.25)\b"
UPDATED_TOTAL = r"\b1(?:[ .\u00a0\u202f]?251[.,]25|,251\.25)\b"


def open_fixture() -> tuple[dict, BytesIO]:
    return {"format": "csv", "size_bytes": len(CSV)}, BytesIO(CSV)


class PythonCsvEvals(unittest.IsolatedAsyncioTestCase):
    async def test_second_python_round_runs_with_its_own_setup(self):
        runner = SandboxPool.configured()
        if runner is None or not runner.available:
            self.skipTest("The installed local gVisor Python runner is required")

        model = os.environ.get("OMNICHAT_MODEL", "gemma-4-26b-a4b-it-nvidia-nvfp4-vllm-serve")
        url = os.environ.get("OMNICHAT_LLM_POOL_URL", "http://127.0.0.1:8011")
        trials = int(os.environ.get("OMNICHAT_EVAL_TRIALS", "3"))
        self.assertGreater(trials, 0)
        async with httpx.AsyncClient(base_url=url, timeout=60, trust_env=False) as client:
            pool = LLMPool(client, model)
            self.assertIn(model, await pool.loaded_chat_models())
            for trial in range(1, trials + 1):
                with self.subTest(model=model, trial=trial):
                    conversation = Conversation(model=model)
                    tool = RunPython(runner, owner="python-csv-eval", open_csv=open_fixture)
                    events = [event async for event in conversation.reply(
                        pool, QUESTION, handlers=[tool], turn_notes=prompts.DEFAULT_CSV_ATTACHMENT, trace_pool=True,
                    )]
                    activity = [event for event in events if event["type"] == "tool_call"]
                    self.assertEqual(events[-1], {"type": "done"})
                    self.assertFalse([event for event in activity if event["status"] == "failed"])
                    trace, = (event for event in events if event["type"] == "pool_trace")
                    requests = [json.loads(exchange["request"]) for exchange in trace["exchanges"]]
                    self.assertGreaterEqual(len(requests), 3, "Expected CSV inspection and calculation in separate rounds")
                    first_results = [json.loads(item["content"])["stdout"] for item in requests[1]["messages"]
                                     if item["role"] == "tool"]
                    self.assertEqual(len(first_results), 1, "Expected one call to read the column names")
                    for column in ("invoice_id", "payment_state", "amount_eur"):
                        self.assertIn(column, first_results[0])
                    messages = requests[-1]["messages"]
                    results = [item for item in messages if item["role"] == "tool"]
                    outputs = {item["tool_call_id"]: json.loads(item["content"])["stdout"] for item in results[1:]}
                    calculation_id = next(
                        (call_id for call_id, stdout in outputs.items() if re.search(TOTAL, stdout)), None,
                    )
                    self.assertIsNotNone(calculation_id, f"Expected the invoice total in a later tool result. Got {outputs}")
                    answer = "".join(event["text"] for event in events if event["type"] == "delta")
                    self.assertRegex(answer, TOTAL)

                    calculation = next(call for item in messages for call in item.get("tool_calls", ())
                                       if call["id"] == calculation_id)
                    code = json.loads(calculation["function"]["arguments"])["code"]
                    deadline = asyncio.get_running_loop().time() + 46
                    with BytesIO(UPDATED_CSV) as source:
                        replay = await runner.run(deadline, code=code, fairness_key="python-csv-eval", csv_input=(source, len(UPDATED_CSV)))
                    self.assertEqual(replay.exit_code, 0)
                    self.assertFalse(replay.stdout_truncated)
                    self.assertRegex(replay.stdout, UPDATED_TOTAL, "The calculation must use the CSV in its own sandbox")
