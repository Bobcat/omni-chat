"""List and load models and stream replies through LLM Pool."""

from base64 import b64encode
from collections.abc import AsyncGenerator, Iterable
import json
from math import isfinite
from typing import Any
from urllib.parse import quote

import httpx

from app.config import LIMITS

from .tool_text import _ToolTextFilter
from .trace import PoolTrace


class PoolError(RuntimeError):
    pass


class ContextLimitExceeded(PoolError):
    code = "context_limit_exceeded"
    emitted = False


class ModelLoadRejected(PoolError):
    """The pool refused a load or the request could not be sent."""


_CONTEXT_LIMIT_MESSAGE = "This request exceeds the model’s context limit. Try sending less text or starting a new chat."

_TOKEN_METRICS = {"engine_prompt_tokens", "engine_cached_prompt_tokens", "engine_output_tokens",
                  "engine_reasoning_tokens", "engine_context_window"}
_TIMING_METRICS = {"engine_queue_wait_ms", "backend_inference_wall_ms", "engine_total_wall_ms",
                   "engine_outside_backend_wall_ms", "pool_total_wall_ms", "engine_tokenize_ms",
                   "gpu_time_to_first_token_ms", "gpu_generate_total_ms", "gpu_decode_after_first_token_ms",
                   "engine_tokens_per_second"}


def _round_metrics(metrics: dict) -> dict[str, int | float]:
    result = {}
    for key, value in metrics.items():
        if type(value) is int and value >= 0:
            if key in _TOKEN_METRICS or key in _TIMING_METRICS:
                result[key] = value
        elif key in _TIMING_METRICS and type(value) is float and isfinite(value) and value >= 0:
            result[key] = value
    return result


def _only_reasoning(step: dict) -> bool:
    # A buffered tool request can consume tokens without producing visible text.
    metrics = step.get("metrics", {})
    output = metrics.get("engine_output_tokens")
    reasoning = metrics.get("engine_reasoning_tokens")
    if output is None or reasoning is None:
        return bool(reasoning) or "reasoning" in step
    return reasoning > 0 and output <= reasoning + 16  # Allow for message headers.


def _check_reply_error(raw: str | bytes, key: str, emitted: bool = False) -> None:
    try:
        payload = json.loads(raw)
    except ValueError:
        return
    error = payload.get(key) if isinstance(payload, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    if code == ContextLimitExceeded.code:
        error = ContextLimitExceeded(_CONTEXT_LIMIT_MESSAGE)
        error.emitted = emitted
        raise error
    if isinstance(code, str) and (code == "timeout" or code.endswith("_timeout")):
        raise TimeoutError


def _context_limit(entry: dict) -> dict:
    limit = entry.get("context_limit_tokens")
    if type(limit) is not int or limit <= 0:
        return {}
    limits = {"context_limit_tokens": limit}
    bound = entry["capabilities"].get("tool_image_tokens")
    if entry["resolved_backend"] == "vllm_serve" and type(bound) is int and 0 < bound < limit:
        limits["tool_image_tokens"] = bound
    return limits


def output_budget(max_output_tokens: int, level: str | None, window: int | None = None) -> int:
    thinking = level not in (None, "none", "disabled")
    ceiling = LIMITS.output_tokens.thinking if thinking else LIMITS.output_tokens.off
    if window:
        budget = max(1, window // (4 if thinking else 8))
    elif max_output_tokens < 8192:
        budget = 4096 if thinking else 1024
    else:
        budget = 8192 if thinking else 4096
    return min(max_output_tokens, ceiling, budget)


class LLMPool:
    def __init__(
        self, client: httpx.AsyncClient, model: str, *, remote_chat_models: Iterable[str] = (),
        temporary_models: list[str] | None = None,
        reasoning_defaults: dict[str, str] | None = None, use_recommended_decoding: bool = True,
    ):
        self.client = client
        self.model = model
        self.temporary_models = temporary_models
        self.remote_chat_models = frozenset(remote_chat_models)
        self.reasoning_defaults = reasoning_defaults or {}
        self.use_recommended_decoding = use_recommended_decoding

    def is_remote_chat_model(self, model: str) -> bool:
        return model in self.remote_chat_models

    async def chat_models(self, *, include_remote: bool = False) -> dict[str, dict]:
        try:
            response = await self.client.get("/v1/admin/models", timeout=5.0)
            response.raise_for_status()
            models = {}
            for entry in response.json()["models"]:
                name = entry["name"]
                capabilities = entry["capabilities"]
                if ("text" not in capabilities["modalities"] or capabilities["multi_turn"] is not True
                        or capabilities["tool_calling"] is not True):
                    continue
                remote = entry["resolved_backend"].endswith("_remote")
                if remote:
                    if (not include_remote or not self.is_remote_chat_model(name) or entry["is_loaded"] is not True
                            or capabilities.get("ordered_system_messages") is not True):
                        continue
                default = self.reasoning_defaults.get(name, capabilities.get("reasoning_default"))
                models[name] = {**entry, "remote": remote, "reasoning_default": default}
            return models
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise PoolError("The model list is unavailable.") from exc

    @staticmethod
    def loaded_controls(models: dict[str, dict]) -> dict[str, dict]:
        return {
            name: {
                "thinking_modes": entry["capabilities"]["thinking_modes"],
                "reasoning_efforts": entry["capabilities"]["reasoning_efforts"],
                "reasoning_default": entry.get("reasoning_default"),
            }
            for name, entry in models.items() if entry["is_loaded"] is True
        }

    async def loaded_chat_models(self, *, include_remote: bool = False) -> dict[str, dict]:
        try:
            models = await self.chat_models(include_remote=include_remote)
            return {
                name: {
                    **controls,
                    "remote": models[name]["remote"],
                    "can_request_prompt": models[name]["resolved_backend"] == "vllm_serve",
                    **_context_limit(models[name]),
                    "tool_loop_reasoning": models[name]["capabilities"]["tool_loop_reasoning"],
                    "max_output_tokens": models[name]["capabilities"]["max_output_tokens"],
                    "ordered_system_messages": models[name]["capabilities"].get("ordered_system_messages") is True,
                }
                for name, controls in self.loaded_controls(models).items()
            }
        except (KeyError, TypeError) as exc:
            raise PoolError("The loaded model list is unavailable.") from exc

    async def loaded_local_model(self) -> dict | None:
        """Only use the configured local model, already loaded, with thinking off."""
        if self.model and not self.is_remote_chat_model(self.model):
            entry = (await self.chat_models()).get(self.model)
            if (entry and entry["is_loaded"] is True and entry["resolved_backend"] == "vllm_serve"
                    and "disabled" in entry["capabilities"].get("thinking_modes", ())):
                return entry
        return None

    async def selector_window(self, temporary: bool) -> int:
        if temporary and self.temporary_models is not None and self.model not in self.temporary_models:
            return 0
        entry = await self.loaded_local_model()
        if entry and "json_schema" in entry["capabilities"].get("response_formats", ()):
            return _context_limit(entry).get("context_limit_tokens", 0)
        return 0

    async def local_output(self, instructions: str, text: str, max_tokens: int, *, schema: dict | None = None) -> str:
        body = {
            "model": self.model, "allow_remote": False, "stream": False, "thinking": "disabled",
            "instructions": instructions, "input": text, "fairness_key": "omni-chat",
            "decoding": {"temperature": 0.1, "max_tokens": max_tokens},
        }
        if schema:
            body["response_format"] = {"type": "json_schema", "json_schema": {
                "name": "selection", "strict": True, "schema": schema}}
        try:
            response = await self.client.post("/v1/responses", json=body)
            data = response.raise_for_status().json()
            metrics = data["metrics"]
            if (data["model"] != self.model or metrics["engine_finish_reason"] != "stop"
                    or data.get("reasoning_text") or metrics.get("engine_reasoning_tokens")
                    or not isinstance(data["output_text"], str)):
                raise ValueError
            return data["output_text"]
        except (httpx.HTTPError, ValueError, KeyError, TypeError, RecursionError) as exc:
            raise PoolError("Local model request failed.") from exc

    async def select_positions(self, instructions: str, text: str) -> list[int]:
        schema = {"type": "object", "required": ["positions"], "additionalProperties": False,
                  "properties": {"positions": {"type": "array", "items": {"type": "integer"}}}}
        try:
            result = json.loads(await self.local_output(instructions, text, 900, schema=schema))
            ids = result["positions"]
            if (len(result) != 1 or not isinstance(ids, list) or not all(type(i) is int for i in ids)
                    or len(ids) != len(set(ids))):
                raise ValueError
            return ids
        except (ValueError, KeyError, TypeError, RecursionError) as exc:
            raise PoolError("History selection failed.") from exc

    async def set_model_loaded(self, model: str, *, loaded: bool, overrides: dict | None = None) -> str:
        operation = "load" if loaded else "unload"
        message = f"The pool could not {operation} the model."
        try:
            response = await self.client.post(
                f"/v1/admin/models/{quote(model, safe='')}/{operation}",
                json=overrides, timeout=httpx.Timeout(LIMITS.model_load_timeout_s, connect=LIMITS.llm_connect_timeout_s),
            )
            if loaded and response.status_code in {400, 404, 409, 422}:
                raise ModelLoadRejected(message)
            response.raise_for_status()
            return response.json()["runtime_state"]
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            if loaded and isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
                raise ModelLoadRejected(message) from exc
            raise PoolError(message) from exc

    async def stream_reply(
        self,
        messages: list[dict[str, Any]],
        *,
        instructions: str,
        model: str | None = None,
        tools: list[dict[str, Any]] | None = None,
        tools_closed: bool = False,
        thinking: str | None = None,
        reasoning_effort: str | None = None,
        ordered_system_messages: bool = True,
        max_output_tokens: int = 4096,
        context_limit_tokens: int | None = None,
        allow_remote: bool = False,
        can_request_prompt: bool = False,
        trace: PoolTrace | None = None,
        with_context_usage: bool = False,
        round_details: dict[str, Any] | None = None,
        tool_image: tuple[str, bytes] | None = None,
    ) -> AsyncGenerator[str | dict[str, Any] | list[dict[str, Any]], None]:
        model = model or self.model
        if allow_remote and not self.is_remote_chat_model(model):
            raise PoolError("This API model is unavailable for chat.")
        payload = {
            "model": model,
            "messages": messages,
            "instructions": instructions,
            # vLLM counts reasoning against the same limit as the answer.
            "decoding": {
                "use_recommended": self.use_recommended_decoding,
                "max_tokens": output_budget(max_output_tokens, reasoning_effort or thinking, context_limit_tokens),
            },
            "stream": True,
            "allow_remote": allow_remote,
            "fairness_key": "omni-chat",
        }
        if not ordered_system_messages:
            system_text = [message["content"] for message in messages if message["role"] == "system"]
            if system_text:
                payload["instructions"] += "\n\n" + "\n\n".join(system_text)
                payload["messages"] = [message for message in messages if message["role"] != "system"]
        if with_context_usage:
            payload["stream_batch_ms"] = 40
        if thinking is not None:
            payload["thinking"] = thinking
        if reasoning_effort is not None:
            payload["reasoning_effort"] = reasoning_effort
        if tools:
            payload["tools"] = tools
            if tools_closed:
                payload["tool_choice"] = "none"
            if not allow_remote:
                payload["parallel_tool_calls"] = True
        if trace:
            if can_request_prompt and not allow_remote:
                payload["return_prompt_text"] = True
            trace.start(payload)
        if tool_image:
            if allow_remote or self.is_remote_chat_model(model):
                raise PoolError("Tool images require a local model.")
            # Call IDs may repeat in older turns. Only attach to the latest matching receipt.
            key, png = tool_image
            live = payload["messages"].copy()
            for i in reversed(range(len(live))):
                if live[i].get("tool_call_id") == key and live[i]["role"] == "tool":
                    live[i] = {**live[i], "content": [
                        {"type": "text", "text": live[i]["content"]},
                        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + b64encode(png).decode()}},
                    ]}
                    break
            else:
                raise PoolError("Missing image receipt.")
            payload = {**payload, "messages": live}
        # A model can emit a tool frame as text even after its tools are withdrawn.
        # Only structured tool_calls are executable, and raw frames are not chat text.
        text_filter = None
        if tools_closed or (messages and messages[-1]["role"] == "tool"):
            text_filter = _ToolTextFilter(answer_only=tools_closed or not tools)
        has_answer_text = emitted = False
        try:
            async with self.client.stream("POST", "/v1/responses", json=payload) as response:
                if response.status_code == 400:
                    _check_reply_error(await response.aread(), "detail")
                if response.status_code == 504:
                    raise TimeoutError
                response.raise_for_status()
                if trace:
                    trace.state = "partial"
                event = ""
                # llm-pool emits one JSON data line per SSE event.
                async for line in response.aiter_lines():
                    if line.startswith("event:"):
                        event = line.removeprefix("event:").strip()
                    elif line.startswith("data:"):
                        if event.endswith(".delta"):
                            emitted = True
                        if event in ("response.output_text.delta", "response.reasoning_text.delta"):
                            delta = json.loads(line.removeprefix("data:"))["delta"]
                            if not isinstance(delta, str):
                                raise PoolError("llm-pool sent an invalid text fragment.")
                            if trace:
                                trace.add(event.split(".")[1], delta)
                            if event == "response.reasoning_text.delta":
                                if delta:
                                    yield {"type": "reasoning_delta", "text": delta}
                                continue
                            if text_filter is not None:
                                delta = text_filter.feed(delta)
                            has_answer_text |= bool(delta.strip())
                            if delta:
                                yield delta
                        elif event == "response.metrics" and (with_context_usage or round_details is not None):
                            data = json.loads(line.removeprefix("data:"))
                            metrics = data.get("metrics") if isinstance(data, dict) else None
                            if not isinstance(metrics, dict):
                                continue
                            if round_details is not None and (values := _round_metrics(metrics)):
                                round_details["metrics"] = values
                            if not with_context_usage:
                                continue
                            prompt = metrics.get("engine_prompt_tokens")
                            output = metrics.get("engine_output_tokens")
                            limit = metrics.get("engine_context_window")
                            if all(type(value) is int and value >= 0 for value in (prompt, output, limit)) and limit:
                                yield {"type": "context_usage", "used": prompt + output, "limit": limit, "model": model}
                        elif event == "response.completed":
                            completed = json.loads(line.removeprefix("data:"))
                            if not isinstance(completed, dict):
                                raise PoolError("llm-pool sent an invalid completion.")
                            if trace:
                                trace.completed = completed
                                trace.state = "completed"
                            reason = completed.get("finish_reason")
                            if round_details is not None and reason in ("stop", "length", "tool_calls", "cancelled"):
                                round_details["finish_reason"] = reason
                            reasoning = completed.get("reasoning_text")
                            if isinstance(reasoning, str):
                                yield {"type": "model_reasoning", "text": reasoning}
                            calls = completed.get("tool_calls", [])
                            if not isinstance(calls, list):
                                raise PoolError("llm-pool sent invalid tool calls.")
                            if reason == "length" and calls:
                                raise PoolError("llm-pool sent tool calls after reaching the output limit.")
                            can_continue = reason == "length" and tools and not tools_closed and round_details is not None
                            if text_filter is not None:
                                tail = text_filter.finish()
                                has_answer_text |= bool(tail.strip())
                                if tail:
                                    yield tail
                                if text_filter.discarded and not (can_continue or tools_closed or has_answer_text or calls):
                                    raise PoolError("The model tried to call a tool instead of answering.")
                            if calls:
                                yield calls
                            elif not has_answer_text:
                                if can_continue and not _only_reasoning(round_details):
                                    return
                                if reason == "length":
                                    raise PoolError(
                                        "The model used its output limit before answering. "
                                        "Try a lower thinking setting or a shorter request."
                                    )
                                if tools_closed and reason not in ("stop", None):
                                    raise PoolError("The model returned an empty reply.")
                            return
                        elif event == "response.failed":
                            _check_reply_error(line.removeprefix("data:"), "error", emitted)
                            raise PoolError("llm-pool failed to generate the reply.")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in {404, 409}:
                raise PoolError(f"Model {model} is unavailable. Select a loaded model.") from exc
            raise PoolError(
                f"llm-pool rejected the request (HTTP {exc.response.status_code})."
            ) from exc
        except httpx.TimeoutException as exc:
            raise TimeoutError from exc
        except httpx.RequestError as exc:
            raise PoolError("The connection to llm-pool could not complete.") from exc
        except (json.JSONDecodeError, KeyError, TypeError) as exc:
            raise PoolError("llm-pool sent an invalid reply.") from exc

        raise PoolError("llm-pool ended the reply early.")
