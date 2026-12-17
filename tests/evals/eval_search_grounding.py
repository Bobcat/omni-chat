"""Opt-in model evals. Run from the repo root:

    .venv/bin/python -m unittest discover -s tests/evals -p 'eval_*.py'

Set OMNICHAT_EVAL_PROFILE to "baseline" or "google" for fixed sampling,
or "model" to keep the app's sampling. The default runs both fixed profiles
three times each.
OMNICHAT_EVAL_TRIALS sets the trial count. OMNICHAT_LLM_POOL_URL and
OMNICHAT_MODEL select the running model. Use OMNICHAT_EVAL_THINKING or
OMNICHAT_EVAL_REASONING_EFFORT to set an advertised thinking control.
Search hits are synthetic. Cases with `local_tools` also offer the local
file and execution tools. The eval scores using those tools as an error
and runs no generated code.
"""

from datetime import date, datetime
import json
import os
from pathlib import Path
import re
from time import perf_counter
import unittest
from unittest.mock import Mock, patch

import httpx

from app.attachments import AttachmentError
from app.attachments.service import Attachments
from app.conversation.controller import Conversation
from app.conversation.tool_selection import select_reply_tools, select_text_tools
from app.tools.web_search import WebSearch
from app.upstreams.llm.client import LLMPool
from app.upstreams.runner.client import PythonRunnerClient, RunnerError


CLOCK = datetime.fromisoformat("2026-12-02T18:25:00+01:00")
PROFILES = {
    "baseline": {"temperature": 0.6, "top_p": 0.95, "top_k": 1},
    "google": {"temperature": 1.0, "top_p": 0.95, "top_k": 64},
}


class EvalPoolClient(httpx.AsyncClient):
    def __init__(self, base_url, sampling):
        super().__init__(base_url=base_url, timeout=httpx.Timeout(120.0, connect=5.0))
        self.sampling = sampling

    def stream(self, method, url, *, json, **kwargs):
        payload = {**json, "decoding": {**json["decoding"], **self.sampling}}
        return super().stream(method, url, json=payload, **kwargs)


def matches(pattern, value):
    return re.search(pattern, value, re.IGNORECASE) is not None


async def evaluate(pool, case, controls=None):
    searches = []
    routes = case["searches"]
    matched = set()

    def search(request):
        if request.method != "POST" or request.url.path != "/v1/tools/search":
            raise AssertionError(f"Unexpected replay request: {request.method} {request.url.path}")
        query = json.loads(request.content)["query"]
        searches.append(query)
        # A combined query cannot satisfy two separate lookup requirements.
        for name, route in routes.items():
            if matches(route["query"], query):
                matched.add(name)
                return httpx.Response(200, json={"results": route["results"]})
        return httpx.Response(200, json={"results": []})

    async with httpx.AsyncClient(
        base_url="https://search.example", transport=httpx.MockTransport(search)
    ) as search_client:
        conversation = Conversation(messages=list(case.get("history", [])))
        text_tools = []
        if case.get("local_tools"):
            message = "Unexpected local tool call in the search eval."
            runner = Mock(spec=PythonRunnerClient, available=True)
            runner.run.side_effect = RunnerError(message)
            attachments = Mock(spec=Attachments)
            attachments.reserve_csv.side_effect = AttachmentError(message)
            text_tools, _ = select_text_tools(
                runner, attachments, owner="eval", chat_id="eval", allow_csv_output=True,
                csv_file=None, audio_id=None, accept_transcription=None, voice_connected=lambda: False, allow_bash=True,
            )
        handlers = select_reply_tools(
            WebSearch(search_client, market="the Netherlands"), follow_up=bool(conversation.messages),
            other_tools=text_tools,
        )
        with (
            patch("app.conversation.controller.datetime") as clock,
            patch("app.tools.web_search.date", wraps=date) as search_date,
        ):
            clock.now.return_value.astimezone.return_value = CLOCK
            search_date.today.return_value = CLOCK.date()
            events = [event async for event in conversation.reply(
                pool, case["prompt"], controls=controls, handlers=handlers,
            )]

    answer = "".join(event["text"] for event in events if event["type"] == "delta")
    tool_errors = [f"no matching search for {name}" for name in sorted(routes.keys() - matched)]
    tool_errors.extend(event["error"] for event in events if event.get("status") == "failed")
    unexpected = {event["name"] for event in events if event["type"] == "tool_call"} - {"web_search"}
    tool_errors.extend(f"called {name} when no local tool was needed" for name in sorted(unexpected))
    if not routes and searches:
        tool_errors.append("searched when no external evidence was needed")

    answer_errors = [event["message"] for event in events if event["type"] == "error"]
    answer_errors.extend(
        f"missing {label}" for label, pattern in case["answer"].items() if not matches(pattern, answer)
    )
    answer_errors.extend(
        f"stated {label}" for label, pattern in case.get("reject", {}).items() if matches(pattern, answer)
    )
    urls = [source["url"] for event in events if event.get("status") == "completed"
            for source in event.get("sources", ())]
    citations = {
        int(number)
        for group in re.findall(r"\[\s*(\d+(?:\s*,\s*\d+)*)\s*\]", answer)
        for number in group.split(",")
    }
    if citations - set(range(1, len(urls) + 1)):
        answer_errors.append("cited a result that was not returned")
    for url in case.get("cite", []):
        if not any(number in citations and hit == url for number, hit in enumerate(urls, 1)):
            answer_errors.append(f"did not cite {url}")
    return searches, answer, tool_errors, answer_errors


class SearchGroundingEvals(unittest.IsolatedAsyncioTestCase):
    async def test_search_grounding(self):
        cases = json.loads(Path(__file__).with_name("search_grounding_cases.json").read_text(encoding="utf-8"))
        selection = os.environ.get("OMNICHAT_EVAL_PROFILE", "both")
        self.assertIn(selection, (*PROFILES, "both", "model"))
        controls = {
            key: value for key in ("thinking", "reasoning_effort")
            if (value := os.environ.get(f"OMNICHAT_EVAL_{key.upper()}"))
        }
        trials = int(os.environ.get("OMNICHAT_EVAL_TRIALS", "3"))
        self.assertGreater(trials, 0)
        url = os.environ.get("OMNICHAT_LLM_POOL_URL", "http://127.0.0.1:8011")
        model = os.environ.get("OMNICHAT_MODEL", "gemma-4-26b-a4b-it-nvidia-nvfp4-vllm-serve")

        print(f"\nSearch grounding with {model} {controls}, {trials} trial(s) per case", flush=True)
        profiles = {"model": {}} if selection == "model" else PROFILES
        for profile, sampling in profiles.items():
            if selection not in (profile, "both"):
                continue
            start = perf_counter()
            counts = {"tool": 0, "answer": 0, "both": 0}
            async with EvalPoolClient(url, sampling) as client:
                pool = LLMPool(client, model)
                for case in cases:
                    for trial in range(1, trials + 1):
                        with self.subTest(profile=profile, case=case["name"], trial=trial):
                            queries, answer, tool_errors, answer_errors = await evaluate(pool, case, controls)
                            counts["tool"] += not tool_errors
                            counts["answer"] += not answer_errors
                            counts["both"] += not (tool_errors or answer_errors)
                            self.assertFalse(
                                tool_errors or answer_errors,
                                f"Tool: {tool_errors}\nAnswer: {answer_errors}\nQueries: {queries}\n{answer}",
                            )
            total = len(cases) * trials
            print(f"{profile} {sampling}: {counts} / {total} in {perf_counter() - start:.1f}s", flush=True)
