"""Prepare a tool batch, run calls concurrently and record results in request order."""

import asyncio
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass
import json
import logging
from traceback import clear_frames, walk_tb
from typing import Any

from app.agent.tools.contract import MalformedToolArguments, PreparedCall, ReplyTool, ToolError
from app.chats.turns import ChatTurn, tool_event
from app.upstreams.llm.client import PoolError

UNEXPECTED_TOOL_ERROR = "The tool failed unexpectedly."


def _tool_error(tool, exc, files=None):
    # Finished calls can retain file snapshots through chained tracebacks.
    error = exc
    while error is not None:
        clear_frames(error.__traceback__)
        error = error.__context__
    if isinstance(exc, ToolError):
        return exc
    # Exception messages can contain private input. Log the type and stack only.
    stack = "\n".join(f"  {frame.f_code.co_filename}:{line} in {frame.f_code.co_name}"
                      for frame, line in walk_tb(exc.__traceback__))
    logging.getLogger(__name__).error("Unexpected %s in %s\n%s", type(exc).__name__, tool["name"], stack)
    return ToolError(UNEXPECTED_TOOL_ERROR, files=files)


def _tool_call(call: dict[str, Any]) -> tuple[str, str, str]:
    try:
        function = call["function"]
        call_id, name, arguments = call["id"], function["name"], function["arguments"]
        if (
            call["type"] == "function"
            and isinstance(name, str)
            and name.strip()
            and isinstance(call_id, str)
            and call_id.strip()
            and isinstance(arguments, str)
        ):
            return call_id, name, arguments
    except (KeyError, TypeError):
        pass
    raise PoolError("llm-pool requested an invalid tool call.")


def record_calls(turn: ChatTurn, calls: list[dict]) -> list[tuple[str, str, str]]:
    parsed_calls = [_tool_call(call) for call in calls]
    turn.messages[-1]["tool_calls"] = [
        {"id": key, "type": "function", "function": {"name": name, "arguments": arguments}}
        for key, name, arguments in parsed_calls
    ]
    turn.rounds[-1]["tools"] = [{"call_id": key, "name": name} for key, name, _ in parsed_calls]
    return parsed_calls


def check_call_ids(calls, seen_ids):
    for call_id, _, _ in calls:
        if call_id in seen_ids:
            raise PoolError("llm-pool repeated a tool call ID.")
        seen_ids.add(call_id)


@dataclass
class ToolBatch:
    items: list[tuple[dict, ReplyTool | None, PreparedCall | None, ToolError | None]]
    discard_on_stop: bool = False


def prepare_batch(calls, tools, handlers, unavailable, *, refused: bool, users) -> ToolBatch:
    batch = []
    viewing = False
    for (_, name, arguments), tool in zip(calls, tools, strict=True):
        if name == "view_image" and name in handlers:
            if viewing:
                batch.append((tool, handlers[name], None, ToolError("View only one image per round.")))
                continue
            viewing = True
            handlers[name].image = None
        if refused:
            if name not in handlers:
                tool["unknown"] = True
            batch.append((tool, None, None, ToolError("No tools are available for the rest of this reply.")))
            continue
        handler = handlers[name]
        try:
            if name in unavailable:
                raise ToolError(unavailable[name])
            prepared = handler.prepare(arguments, tool=tool, users=users)
        except MalformedToolArguments as exc:
            tool.update(outcome="failed", error=str(exc))
            raise PoolError(str(exc)) from exc
        except (PoolError, MemoryError):
            raise
        except Exception as exc:
            batch.append((tool, handler, None, _tool_error(tool, exc)))
        else:
            batch.append((tool, handler, prepared, None))
    return ToolBatch(batch)


async def run_batch(batch: ToolBatch, turn: ChatTurn, *,
                    temporary: bool, charge: Callable | None) -> AsyncGenerator[dict, None]:
    round_number = turn.rounds[-1]["number"]
    tasks = {}
    results = {}

    def record(tool, payload, outcome):
        content = json.dumps(payload, ensure_ascii=False)
        results[tool["call_id"]] = content
        tool["outcome"] = outcome
        tool["truncated"] = bool(payload.get("truncated"))
        if charge:
            charge(content)
        return tool_event(round_number, tool, payload=payload)

    def finish(tool, handler, prepared):
        call_id = tool["call_id"]
        try:
            result = handler.finish(tasks[call_id].result())
        except (PoolError, MemoryError):
            raise
        except Exception as exc:
            error = _tool_error(tool, exc, prepared.publication)
            payload = {"error": str(error)}
            if error.files is not None:
                payload["files"] = error.files
            return record(tool, payload, error.outcome)
        return record(tool, result.payload, result.outcome)

    try:
        for tool, handler, prepared, error in batch.items:
            call_id = tool["call_id"]
            if prepared is None:
                yield record(tool, {"error": str(error)}, error.outcome)
            else:
                if "query" in prepared.activity:
                    tool["query"] = prepared.activity["query"]
                tasks[call_id] = asyncio.create_task(prepared.timed_run(tool))
                status = "waiting" if prepared.ready is not None else "started"
                yield tool_event(round_number, tool, status, **prepared.activity)

        for tool, handler, prepared, _ in batch.items:
            call_id = tool["call_id"]
            if call_id not in tasks:
                continue
            assert handler is not None
            assert prepared is not None
            if prepared.ready is not None:
                await asyncio.wait((tasks[call_id], prepared.ready), return_when=asyncio.FIRST_COMPLETED)
                if prepared.ready.done():
                    yield tool_event(round_number, tool, "started")
            if not tasks[call_id].done():
                await asyncio.wait((tasks[call_id],))
            event = finish(tool, handler, prepared)
            if prepared.file_changes and not temporary:
                event["file_changes"] = prepared.file_changes
            yield event
    except (asyncio.CancelledError, GeneratorExit, PoolError):
        # Later calls may already have published files when an earlier result exceeds the limit.
        for tool, handler, prepared, _ in batch.items:
            call_id = tool["call_id"]
            task = tasks.get(call_id)
            if call_id in results or task is None:
                continue
            try:
                if task.done() and not task.cancelled():
                    finish(tool, handler, prepared)
                elif prepared.publication == "unknown":
                    tool.update(outcome="cancelled", error="Tool call was cancelled.")
            except PoolError:
                batch.discard_on_stop = True
        raise
    finally:
        for tool, _, prepared, _ in batch.items:
            key = tool["call_id"]
            tool["files"] = (prepared and prepared.publication) or "unchanged"
            if key in results:
                turn.messages.append({"role": "tool", "tool_call_id": key, "content": results[key]})
        if tasks:
            for task in tasks.values():
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks.values(), return_exceptions=True)
