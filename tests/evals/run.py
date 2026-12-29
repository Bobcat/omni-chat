"""Run the quick checks once on one loaded model. See docs/bash-python-experiment.md."""

import argparse
import asyncio
from collections import defaultdict
import json
import os
from pathlib import Path
import re
import secrets
from tempfile import mkdtemp
from time import monotonic
from unittest.mock import patch

from fastapi import HTTPException
import httpx

from app.config import ChatSettings, LIMITS, load_settings
from app.conversation.controller import Conversation
from app.conversation.tool_selection import select_reply_tools
from app.main import reply_controls, require_loaded_model
from app.tools.web_search import WebSearch
from app.upstreams.llm.client import LLMPool, PoolError
from app.upstreams.sandbox.client import SandboxError, SandboxPool
from . import eval_python_tool_choice as choice, eval_search_grounding as grounding
from .code_tasks import NAMES, QUICK, grade, tasks
from .eval_loop_reasoning import fresh_files
from .score_loop_reasoning import usage


class ObservedRunner:
    """Capture exit and stderr before the Python tool reduces them to a diagnostic."""

    def __init__(self, runner):
        self.runner = runner
        self.jobs = []

    @property
    def available(self):
        return self.runner.available

    async def run(self, deadline, **options):
        record = {"program": options["code"]}
        self.jobs.append(record)
        try:
            result = await self.runner.run(deadline, **options)
        except SandboxError as exc:
            if exc.reason in (None, "identity", "disconnect", "unavailable", "restart", "invalid", "runtime_failed"):
                raise RuntimeError(f"Check Sandbox Pool. {exc}") from exc
            record["cause"] = exc.reason or "sandbox"
            raise
        except asyncio.CancelledError:
            record["cause"] = "transfer_or_delivery_timeout"
            raise
        record.update(exit_code=result.exit_code, stderr=result.stderr, stdout=result.stdout,
                      stdout_truncated=result.stdout_truncated, stderr_truncated=result.stderr_truncated,
                      cause=result.stop_reason or result.files_error)
        return result


def classify(c):
    error = c.get("error", "")
    detail = c.get("stderr", "") + c.get("diagnostic", "")
    if c["name"] == "bash":
        # Ignore shifts and dollar signs inside the heredoc body.
        source = re.sub(r"""(?ms)(?<!<)(<<-?[ \t]*['"\\]?(\w+)['"]?[^\n]*\n).*?^\t*\2$""", r"\1", c["program"])
        delimiters = re.findall(r"(?<!<)<<-?(?!<)[ \t]*([^\s;<>|&]+)", source)
        c["heredocs"] = len(delimiters)
        c["unquoted"] = sum(not re.search(r"['\"\\]", d) for d in delimiters)
        c["python_invocations"] = len(re.findall(r"\bpython(?:3(?:\.12)?)?\b", source))
        if re.search(r"[$\x60\\]", source):
            c["review_quoting"] = True
        if c.get("exit_code") == 0 and "Traceback (most recent call last)" in detail:
            c["review_masked_error"] = True
    if c.get("cause") or c.get("outcome") == "succeeded":
        return c.get("cause")
    if "UTF-8 bytes. Limit it" in error:
        return "byte_limit"
    if "exhausted" in error or "No tools are available" in error:
        return "closed"
    if "command not found" in detail or c.get("exit_code") == 127:
        return "missing_command"
    if "IndentationError" in detail or "TabError" in detail:
        return "indentation"
    if "Traceback (" in detail or "SyntaxError" in detail or c.get("diagnostic"):
        return "python"
    if re.search(r"syntax error|bad substitution|unexpected EOF|here-document", detail):
        return "shell"
    return c.get("outcome", "unstarted")


def calls_for(turn, observed):
    # The controller schedules calls in request order. Both tools share the same file lock.
    jobs = iter(observed.jobs if observed else ())
    results = {m["tool_call_id"]: json.loads(m["content"]) for m in turn.messages if m["role"] == "tool"}
    for step in turn.rounds:
        if not step.get("tools"):
            continue
        requests = turn.messages[step["assistant_message"]]["tool_calls"]
        for tool, req in zip(step["tools"], requests, strict=True):
            c = dict(tool, round=step["number"])
            payload = results.get(req["id"], {})
            c.update(payload)
            c["error_bytes"] = sum(len(payload.get(k, "").encode()) for k in ("error", "diagnostic", "stderr"))
            if not observed:
                c.pop("exit_code", None)
            if tool["name"] in ("bash", "run_python"):
                try:
                    args = json.loads(req["function"]["arguments"])
                    program = args.get("command" if tool["name"] == "bash" else "code")
                except (ValueError, AttributeError, RecursionError):
                    program = None
                c["program"] = program if isinstance(program, str) else ""
                c["bytes"] = len(c["program"].encode(errors="replace"))
                if observed and "wait_ms" in tool:
                    job = next(jobs, None)
                    if not job or job["program"] != program:
                        raise ValueError("Sandbox job and call disagree")
                    c.update(job)
            c["cause"] = classify(c)
            yield c
    if next(jobs, None):
        raise ValueError("Unmatched sandbox job")


async def evaluate(pool, controls, runner, group, key, case, directory, *, bash_only=None):
    saved = []
    observed = ObservedRunner(runner) if group not in ("Choice", "Grounding") else None
    start = monotonic()
    if group == "Choice":
        _, _, errors = await choice.evaluate(pool, case, controls=controls, save_turn=saved.append, bash_only=bash_only)
    elif group == "Grounding":
        _, _, tool_errors, answer_errors = await grounding.evaluate(pool, case, controls, save_turn=saved.append,
                                                                    bash_only=bash_only)
        errors = tool_errors + answer_errors
    else:
        errors = []
        owner, files = secrets.token_hex(16), fresh_files(case)
        mock = httpx.MockTransport(lambda req: httpx.Response(200, json={"results": []}))
        async with httpx.AsyncClient(base_url="https://search.example", transport=mock) as offline:
            tools = select_reply_tools(WebSearch(offline), owner=owner, runner=None if bash_only else observed,
                                       files=files, allow_bash=True)
            if bash_only:
                tools.append(bash_only(observed, owner=owner, files=files))
            chat = Conversation(model=pool.model, save_turn=saved.append)
            async for event in chat.reply(pool, case.ask, controls=controls, handlers=tools, uploads=list(case.inputs),
                                          settings=ChatSettings(tool_history_mode="auto", transcript_access=True)):
                if event["type"] == "error":
                    errors.append(event["message"])
    elapsed = monotonic() - start
    turn, = saved
    last = turn.messages[-1]
    answer = last["content"].strip() if last["role"] == "assistant" and not last.get("tool_calls") else ""
    if turn.status != "completed" or not answer:
        errors.append(turn.error_code or "no final answer")
    calls = list(calls_for(turn, observed))
    extra = {}
    if group == "Everyday":
        extra["review_answer"] = True
    elif observed:
        if key == 8 and (pdf := files.entries.get("output/uitgaven.pdf")) and pdf.data:
            (directory / "uitgaven.pdf.bin").write_bytes(pdf.data)
        extra = await grade(key, case, answer, calls, files, runner, owner)
        errors.extend(extra.pop("errors"))
    else:
        extra["mocked"] = True
    review = any(value for record in (extra, *calls) for k, value in record.items()
                 if k.startswith("review_") or k == "unquoted")
    steps = [{k: s[k] for k in ("status", "finish_reason", "metrics") if k in s} for s in turn.rounds]
    return dict(model=pool.model, controls=controls, group=group, case=key, status=turn.status, answer=answer,
                errors=errors, passed=None if extra.get("review_answer") and not errors else not errors,
                review=review, calls=calls, steps=steps, seconds=elapsed,
                **usage(steps), **extra)


def summary(rows):
    groups = defaultdict(list)
    for row in rows:
        groups[row["group"]].append(row)
    print("Group           Pass Review  Calls   Output  Seconds   Flash USD")
    for group, items in groups.items():
        score = f"{sum(r['passed'] for r in items)}/{len(items)}"
        review = sum(r["review"] for r in items)
        calls = sum(len(r["calls"]) for r in items)
        seconds = sum(r["seconds"] for r in items)
        output = sum(r["output"] for r in items) if all(r["output"] is not None for r in items) else "-"
        cost = f"{sum(r['cost'] for r in items):.6f}" if all(r["cost"] is not None for r in items) else "-"
        print(f"{group:14} {score:>5} {review:6} {calls:6} {str(output):>8} {seconds:8.1f} {cost:>11}")


def control_cases():
    yield from (("Choice", c[0], c) for c in choice.CASES)
    searches = json.loads(Path(__file__).with_name("search_grounding_cases.json").read_text())
    yield from (("Grounding", c["name"], c) for c in searches)


async def run(args):
    runner = SandboxPool.configured()
    if not runner or not runner.available:
        raise RuntimeError("Sandbox Pool unavailable")
    suite = [] if args.tasks else list(control_cases())
    suite.extend((NAMES[i], i, c) for i, c in tasks(args.tasks or QUICK).items())
    settings = load_settings()["llm_pool"]
    url = os.environ.get("OMNICHAT_LLM_POOL_URL", "http://127.0.0.1:8011")
    timeout = httpx.Timeout(LIMITS.llm_timeout_s, connect=LIMITS.llm_connect_timeout_s)
    async with httpx.AsyncClient(base_url=url, trust_env=False, timeout=timeout) as client:
        pool = LLMPool(client, args.model, remote_chat_models=settings["remote_chat_models"],
                       reasoning_defaults=settings["reasoning_defaults"],
                       use_recommended_decoding=settings["use_recommended_decoding"])
        controls = await reply_controls(pool, args.model, None, None, include_remote=args.allow_remote)
        if controls.get("allow_remote"):
            if not args.allow_remote or args.model != "deepseek-flash" or 3 in (args.tasks or ()):
                raise ValueError("Only approved Flash quick cases have a remote budget")
            print(f"Flash estimate for {len(suite)} turns: ${len(suite) * 0.0096:.4f}", flush=True)
        directory = Path(mkdtemp(prefix="omni-evals-"))
        print(f"{args.model} · {directory}", flush=True)
        rows = []
        with ((directory / "results.jsonl").open("x") as out,
              patch("app.conversation.model.datetime") as clock,
              patch("app.tools.web_search.date", wraps=grounding.date) as search_date):
            clock.now.return_value.astimezone.return_value = grounding.CLOCK
            search_date.today.return_value = grounding.CLOCK.date()
            for group, key, case in suite:
                row = await evaluate(pool, controls, runner, group, key, case, directory)
                if row["status"] != "completed":
                    await require_loaded_model(pool, args.model, include_remote=args.allow_remote)
                print(json.dumps(row), file=out, flush=True)
                rows.append(row)
        summary(rows)
        return int(any(not row["passed"] for row in rows))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", required=True)
    parser.add_argument("--allow-remote", action="store_true")
    parser.add_argument("--tasks", type=int, nargs="+", choices=list(NAMES), help="Run only these code tasks")
    try:
        raise SystemExit(asyncio.run(run(parser.parse_args())))
    except (OSError, ValueError, RuntimeError, HTTPException, PoolError, SandboxError) as exc:
        parser.error(f"Cannot complete evaluation. {exc}")
