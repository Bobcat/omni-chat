"""Collect bounded request and response data for the Inspector."""

import json


MAX_EXCHANGE_BYTES = 2 * 1024 * 1024


def _fields(data, *names):
    return {k: data[k] for k in names if k in data and type(data[k]) in (str, bool, int, float)}


def _add_prompt(exchange, metadata, size):
    prompt = metadata.get("prompt_text") if isinstance(metadata, dict) else None
    room = MAX_EXCHANGE_BYTES - size - len(b',"prompt_text":')
    if not isinstance(prompt, str) or not 0 < len(prompt) <= room:
        return
    try:
        if len(json.dumps(prompt, ensure_ascii=False).encode()) <= room:
            exchange["prompt_text"] = prompt
    except UnicodeEncodeError:
        pass  # Keep the exchange even when the optional string is malformed.


def _message(data):
    message = _fields(data, "role", "content", "reasoning_content", "tool_call_id")
    if "tool_calls" in data:
        message["tool_calls"] = []
        for call in data["tool_calls"]:
            key, fn = call["id"], call["function"]
            if call["type"] != "function" or not all(isinstance(s, str) for s in (key, fn["name"], fn["arguments"])):
                raise ValueError
            message["tool_calls"].append({"type": "function", "id": key, "function": _fields(fn, "name", "arguments")})
    return message


class PoolTrace:
    """One pending exchange. Only the previous message prefix survives delivery."""

    def __init__(self, mode: str, history: int, transcript_access: bool):
        self.mode = mode
        self.transcript_access = transcript_access
        self.history = history
        self.previous = []
        self.last_round = 0
        self.pending = None

    def start(self, payload):
        self.pending = payload
        self.state = "prepared"
        self.fragments = {}
        self.remaining = MAX_EXCHANGE_BYTES
        self.completed = {}

    def add(self, field, delta):
        self.remaining -= len(delta.encode("utf-8", "replace"))
        if self.remaining >= 0:
            self.fragments.setdefault(field, []).append(delta)

    def event(self, step, error=None):
        payload, self.pending = self.pending, None
        previous, self.previous = self.previous, []
        number = step["number"]
        event = {"type": "pool_trace", "round": number}
        try:
            if self.remaining < 0:
                return event
            request = _fields(payload, "model", "instructions", "thinking", "reasoning_effort",
                              "stream", "stream_batch_ms", "parallel_tool_calls", "tool_choice")
            request["decoding"] = _fields(payload["decoding"], "use_recommended", "max_tokens")
            if "tools" in payload:
                request["tools"] = payload["tools"]
            messages = request["messages"] = [_message(m) for m in payload["messages"]]
            metadata = {"mode": self.mode, "history_messages": self.history, "state": self.state}
            for key in ("image", "selection_error"):
                if key in step:
                    metadata[key] = step[key]
            if "transcript" in step:
                metadata["transcript_access"] = self.transcript_access
                metadata["transcript"] = _fields(step["transcript"], "state", "bytes")
            if error:
                metadata["error_code"] = error
            exchange = {"round": number, "metadata": metadata, "request": request}
            if self.state != "prepared":
                response = exchange["response"] = _fields(step, "finish_reason")
                if "metrics" in step:
                    response["metrics"] = step["metrics"]
                for key in ("output_text", "reasoning_text"):
                    if isinstance(self.completed.get(key), str):
                        response[key] = self.completed[key]
                    elif key in self.fragments:
                        response[key] = "".join(self.fragments[key])
                if "tool_calls" in self.completed:
                    response["tool_calls"] = _message(self.completed)["tool_calls"]
            size = len(json.dumps(exchange, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode())
            if size > MAX_EXCHANGE_BYTES:
                return event
            if payload.get("return_prompt_text"):
                _add_prompt(exchange, self.completed.get("metadata"), size)
            self.previous = messages
            if previous and number == self.last_round + 1 and messages[:len(previous)] == previous:
                event["reuse"] = len(previous)
                request["messages"] = messages[len(previous):]
            self.last_round = number
            return {**event, "exchange": exchange}
        except (ValueError, KeyError, TypeError, RecursionError):
            return event
        finally:
            self.fragments.clear()
            self.completed = {}
